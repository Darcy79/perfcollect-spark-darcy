"""Bounded decoded application-state notifications, without presentation claims."""
import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import hashlib
import importlib.metadata
import json
import math
import multiprocessing
import os
from pathlib import Path
import queue
import re
import struct
import sys
import time
import types

SCHEMA = 'perfcollectios-app-state-probe-v1'
CHANNEL = 'com.apple.instruments.server.services.mobilenotifications'
SDK_VERSION = '11.32.0'
PARENT_DEADLINE_S = 45
SDK_FILES = {
    'services/dvt/instruments/notifications.py': '95d15591fae2c6b80c8c0b93a308aeb1f0f2b578a6e25e34a7536468719ee2bc',
    'dtx/channel.py': '04d6ace2637e4fd8e6a3985fbf23a9ef60bbbab85872d7da564d21f8a55ffbc1',
    'dtx/connection.py': '55c950c77f72d80a122244e9c7e17d8dc17f8a7eb115d4b53d0594dd9c5a94a4',
    'dtx/service.py': '291e2b63327a6e23d863b4edea9f745c9c7fa5d4f70f93fe284d708e80e35192',
    'dtx/_reader.py': '4efe090684d44e57b6d482c93753f3b57e1ebeec6cefb898bca305380a0cbb86',
    'dtx/message.py': '4ddfc9fffeeed01e6fa21069c1dadd519cdad56afafb7c60e6c2624c98dfa5f1',
    'dtx/ns_types.py': '6c5f7b9b0fe55619dafa2f2bd7d18e5a690f8f7954cfc9c3715cb637fb21a541',
    'services/dvt/instruments/dvt_provider.py': '3c295c576b7101c87b7ddeb3da38d4b535d4c2b91e214d998f1c1289d080ff35',
    'dtx_service_provider.py': 'd0f1f14f3632e2715e62073b2e2a39842f26632c80f461ffa89f511eb97e5869',
    'lockdown.py': '5ab5fece55be97334d98b344751f44cbaa771896b6bb5eda57329854305c1a75',
    'remote/remote_service_discovery.py': '654d4c2cdb6876d0e0e0035e07ffeaa0b2db2e1d576c4b19179823d9b48a32cf',
}


class ProbeError(Exception):
    def __init__(self, code, message, stage='capture'):
        super().__init__(message)
        self.code, self.stage = code, stage


@dataclass(frozen=True)
class Limits:
    duration_s: float = 20
    messages: int = 256
    event_bytes: int = 704 * 1024
    message_bytes: int = 64 * 1024
    pending_messages: int = 256
    pending_bytes: int = 704 * 1024
    sdk_queue: int = 256
    sdk_queue_bytes: int = 704 * 1024
    setup_s: float = 8
    close_s: float = 2
    cleanup_s: float = 6
    drain_s: float = 2

    def __post_init__(self):
        for name, upper in (('duration_s', 20), ('setup_s', 8), ('close_s', 2), ('cleanup_s', 6), ('drain_s', 2)):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
                raise ValueError('Invalid finite ' + name)
        for name, upper in (('messages', 256), ('event_bytes', 704*1024), ('message_bytes', 64*1024),
                            ('pending_messages', 256), ('pending_bytes', 704*1024), ('sdk_queue', 256),
                            ('sdk_queue_bytes', 704*1024)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError('Invalid integer ' + name)


def encode(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def host_clock():
    return {'monotonic_ns': time.monotonic_ns(), 'perf_counter_ns': time.perf_counter_ns(), 'time_ns': time.time_ns()}


def wall_observation(table, stage, elapsed_ns):
    entry = table.setdefault(stage, {'count': 0, 'total_ns': 0, 'max_ns': 0})
    entry['count'] += 1
    entry['total_ns'] += max(0, elapsed_ns)
    entry['max_ns'] = max(entry['max_ns'], elapsed_ns)


def wall_since(table, stage, start):
    wall_observation(table, stage, time.perf_counter_ns()-start)


def error_info(exc, stage=None):
    return {'code': getattr(exc, 'code', 'exception'), 'type': type(exc).__name__,
            'stage': stage or getattr(exc, 'stage', 'capture'), 'message': str(exc)[:512]}


def typed(value):
    """Exact supported Python decoded types; no repr/str fallback for unknown values."""
    budget = [0]
    def visit(item, depth):
        budget[0] += 1
        if depth > 8 or budget[0] > 512:
            raise ProbeError('typed_budget', 'Decoded nesting/node limit exceeded', 'serialize')
        kind = type(item)
        ns = sys.modules.get('pymobiledevice3.dtx.ns_types')
        if ns is not None:
            if kind is ns.NSError:
                return {'type': 'NSError', 'code': visit(item.code, depth+1), 'domain': visit(item.domain, depth+1),
                        'user_info': visit(item.user_info, depth+1)}
            if kind is ns.NSDate:
                return {'type': 'NSDate', 'raw_timestamp': visit(item.timestamp, depth+1), 'clock_domain': 'unknown', 'units': 'unknown'}
            if kind is ns.NSUUID:
                return {'type': 'NSUUID', 'bytes_hex': item.bytes.hex()}
            if kind is ns.NSNull:
                return {'type': 'NSNull'}
            if kind is ns.NSMutableArray:
                if len(item) > 64:
                    raise ProbeError('typed_budget', 'NSMutableArray exceeds 64 items', 'serialize')
                return {'type': 'NSMutableArray', 'items': [visit(x, depth+1) for x in item]}
        if item is None:
            return {'type': 'none'}
        if kind is bool:
            return {'type': 'bool', 'value': item}
        if kind is int:
            if item.bit_length() > 128:
                raise ProbeError('typed_budget', 'Integer exceeds 128 bits', 'serialize')
            return {'type': 'int', 'value': item}
        if kind is float:
            return {'type': 'float64', 'little_endian_hex': struct.pack('<d', item).hex(),
                    'finite_value': item if math.isfinite(item) else None}
        if kind in (bytes, str):
            raw = item if kind is bytes else item.encode('utf-8')
            if len(raw) > 8192:
                raise ProbeError('typed_budget', 'String/bytes exceeds 8192 bytes', 'serialize')
            return {'type': 'bytes', 'length': len(raw), 'hex': raw.hex()} if kind is bytes else {'type': 'str', 'value': item}
        if kind is datetime:
            return {'type': 'datetime', 'iso8601': item.isoformat(), 'fold': item.fold, 'clock_domain': 'unknown'}
        if kind in (list, tuple, dict):
            if len(item) > 64:
                raise ProbeError('typed_budget', 'Container exceeds 64 items', 'serialize')
            if kind is dict:
                return {'type': 'dict', 'items': [[visit(k, depth+1), visit(v, depth+1)] for k, v in item.items()]}
            return {'type': 'list' if kind is list else 'tuple', 'items': [visit(x, depth+1) for x in item]}
        raise ProbeError('unsupported_type', 'Decoded type is not supported: ' + kind.__module__[:128] + '.' + kind.__name__[:128], 'serialize')
    return visit(value, 0)


def describe():
    return {'schema': SCHEMA, 'mode': 'describe', 'sdk_imported': False, 'device_commands': False,
            'channel': CHANNEL, 'subscription': 'application_state_only', 'memory_notifications': False,
            'request_scope': 'all_application_state_notifications_no_reviewed_target_filter',
            'raw_source': 'typed_decoded_DTX_callbacks_not_original_wire_bytes',
            'limits': vars(Limits()), 'parent_deadline_s': PARENT_DEADLINE_S,
            'automatic_retry': False, 'pairing': False, 'automatic_tunnel': False,
            'loss_or_drop': 'unknown',
            'device_clock_domain': 'unknown', 'actual_presentation_verified': False,
            'app_fps': 'not_proven', 'real_device_validation': 'not_tested'}


def validate(config):
    if config.get('execute') is not True or config.get('allow_all_apps') is not True:
        raise ValueError('Explicit execute and all-app-state scope required')
    if type(config.get('review')) is not str or not 8 <= len(config['review']) <= 512:
        raise ValueError('Review reference must contain 8..512 characters')
    if type(config.get('app_id')) is not str or re.fullmatch(r'[A-Za-z0-9.-]{1,255}', config['app_id']) is None:
        raise ValueError('Explicit target bundle required')
    if config.get('pid') is not None and (type(config['pid']) is not int or not 0 < config['pid'] < 2**31):
        raise ValueError('Optional target PID must be positive int32')
    if type(config.get('device_id')) is not str or re.fullmatch(r'[A-Za-z0-9-]{4,128}', config['device_id']) is None:
        raise ValueError('Explicit device identity required')
    transport = config.get('transport')
    if type(transport) is not dict or transport.get('kind') not in ('usb', 'rsd'):
        raise ValueError('Explicit USB or existing RSD required')
    if transport['kind'] == 'rsd' and (type(transport.get('host')) is not str or not 1 <= len(transport['host']) <= 255
                                      or type(transport.get('port')) is not int or not 0 < transport['port'] < 65536):
        raise ValueError('Explicit existing RSD host/port required')
    if type(config.get('output')) is not str or not config['output']:
        raise ValueError('Exclusive output required')
    return Limits(**config.get('limits', {}))


def verify_sdk():
    dist = importlib.metadata.distribution('pymobiledevice3')
    if dist.version != SDK_VERSION:
        raise ProbeError('sdk_contract', 'Pinned SDK version differs', 'sdk')
    checks = []
    for name, expected in SDK_FILES.items():
        with Path(dist.locate_file('pymobiledevice3/' + name)).open('rb') as stream:
            blob = stream.read(1024**2 + 1)
        if hashlib.sha256(blob).hexdigest() != expected:
            raise ProbeError('sdk_contract', 'Pinned source differs: ' + name, 'sdk')
        checks.append({'file': name, 'sha256': expected})
    return {'version': dist.version, 'files': checks}


async def bounded(awaitable, seconds, stage):
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait((task,), timeout=seconds)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.wait((task,), timeout=.02)
        if not task.done():
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        elif not task.cancelled():
            task.exception()
        raise
    if task in done:
        return task.result()
    task.cancel()
    await asyncio.wait((task,), timeout=.02)
    if not task.done():
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        raise ProbeError('unsettled_call', 'Cancellation-resistant call; parent deadline remains required', stage)
    if not task.cancelled():
        task.exception()
    raise ProbeError('timeout', 'Stage deadline exceeded', stage)


class Inbox:
    """Synchronous callback admission, bounded encoded queue, no producer task fanout."""
    def __init__(self, limits):
        self.limits = limits
        self.pending = deque()
        self.bytes = 0
        self.total_bytes = 0
        self.seen = self.accepted = self.omitted = 0
        self.error = None
        self.closed = False
        self.close_reason = None
        self.accepting = True
        self.ready = asyncio.Event()
        self.peak_messages = self.peak_bytes = 0
        self.dtx_context = None
        self.deadline = None
        self.after_stop_callbacks = 0
        self.sdk_stats = {'admitted': 0, 'dispatched': 0, 'dequeued': 0, 'rejected': 0, 'after_stop': 0,
                          'peak_messages': 0, 'peak_bytes': 0, 'queued_bytes': 0}
        self.wall = {}

    def fail(self, exc):
        if self.error is None:
            self.error = error_info(exc)
        self.accepting = False
        self.ready.set()

    def offer(self, kind, selector, payload):
        stamp = host_clock()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.accepting = False
            self.ready.set()
        if not self.accepting and self.error is None:
            self.after_stop_callbacks += 1
            return
        self.seen += 1
        if not self.accepting:
            self.omitted += 1
            return
        offer_start = time.perf_counter_ns()
        try:
            if selector is not None and (type(selector) is not str or len(selector.encode('utf-8')) > 1024):
                raise ProbeError('selector_budget', 'Selector missing/oversized', 'serialize')
            stage_start = time.perf_counter_ns()
            typed_payload = typed(payload)
            wall_since(self.wall, 'typed_payload_wall', stage_start)
            record = {'schema': SCHEMA, 'seq': self.seen, 'callback_kind': kind, 'selector': selector,
                      'host_callback': stamp, 'payload': typed_payload, 'raw_completeness': 'supported_decoded_types_complete',
                      'dtx_context': self.dtx_context,
                      'device_time_domain': 'unknown', 'state_semantics': 'unknown', 'actual_presentation_verified': False}
            stage_start = time.perf_counter_ns()
            raw = encode(record)
            wall_since(self.wall, 'encode_wall', stage_start)
            if len(raw) > self.limits.message_bytes:
                raise ProbeError('message_budget', 'Encoded notification exceeds per-message limit', 'admission')
            if self.accepted >= self.limits.messages or self.total_bytes + len(raw) > self.limits.event_bytes:
                raise ProbeError('capture_budget', 'Notification count/total bytes limit reached', 'admission')
            if len(self.pending) >= min(self.limits.pending_messages, self.limits.messages) or self.bytes + len(raw) > min(self.limits.pending_bytes, self.limits.event_bytes):
                raise ProbeError('slow_consumer', 'Bounded pending queue full; rejected notification not saved', 'admission')
            self.pending.append(raw)  # Retain only the bounded encoding, not a duplicate decoded tree.
            self.accepted += 1
            self.total_bytes += len(raw)
            self.bytes += len(raw)
            self.peak_messages = max(self.peak_messages, len(self.pending))
            self.peak_bytes = max(self.peak_bytes, self.bytes)
            self.ready.set()
        except Exception as exc:
            self.omitted += 1
            self.fail(exc)
        finally:
            wall_since(self.wall, 'offer_admission_wall', offer_start)

    def pop(self):
        raw = self.pending.popleft()
        self.bytes -= len(raw)
        if not self.pending:
            self.ready.clear()
        started = time.perf_counter_ns()
        record = json.loads(raw)
        wall_since(self.wall, 'pop_decode_wall', started)
        wall_observation(self.wall, 'encoded_queue_wait_wall', time.perf_counter_ns()-record['host_callback']['perf_counter_ns'])
        return record, raw


class Journal:
    def __init__(self, output):
        self.output = output
        self.events = (output / 'notifications.jsonl').open('xb')
        try:
            self.index = (output / 'confirmed.jsonl').open('xb')
        except BaseException:
            self.events.close()
            raise
        self.rows = self.offset = self.index_bytes = 0
        self.wall = {}
        try:
            self.commit(0, 0, 0)
        except BaseException:
            self.close()
            raise

    def commit(self, rows, event_bytes, index_bytes):
        started = time.perf_counter_ns()
        temp = self.output / 'committed.pending.json'
        value = {'records': rows, 'event_bytes': event_bytes, 'index_bytes': index_bytes,
                 'basis': 'DATA_fsync_then_INDEX_fsync_then_watermark_file_fsync_and_replace'}
        try:
            with temp.open('wb') as stream:
                self.write_sync(stream, encode(value), 'watermark_write_fsync_wall')
            os.replace(temp, self.output / 'committed.json')
        finally:
            wall_since(self.wall, 'watermark_commit_wall', started)

    def write_sync(self, stream, raw, stage):
        started = time.perf_counter_ns()
        try:
            if stream.write(raw) != len(raw):
                raise OSError('Short journal write')
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            wall_since(self.wall, stage, started)

    def append(self, record, raw):
        started = time.perf_counter_ns()
        try:
            return self._append(record, raw)
        finally:
            wall_since(self.wall, 'journal_append_wall', started)

    def _append(self, record, raw):
        ref = {'seq': record['seq'], 'offset': self.offset, 'length': len(raw),
               'sha256': hashlib.sha256(raw).hexdigest(), 'host_persist_attempt': host_clock()}
        index_raw = encode(ref)
        if self.index_bytes + len(index_raw) > 128*1024:
            raise ProbeError('index_budget', 'Confirmation index byte budget exceeded', 'persist')
        self.write_sync(self.events, raw, 'event_write_fsync_wall')
        self.write_sync(self.index, index_raw, 'index_write_fsync_wall')
        self.commit(self.rows+1, self.offset+len(raw), self.index_bytes+len(index_raw))
        self.offset += len(raw)
        self.index_bytes += len(index_raw)
        self.rows += 1
        return ref

    def close(self):
        self.events.close()
        self.index.close()


def write_manifest(output, value):
    raw = encode(value)
    if len(raw) > 64*1024:
        raise ProbeError('manifest_budget', 'Manifest exceeds reserved 64KiB', 'manifest')
    temp = output / 'manifest.pending.json'
    with temp.open('wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, output / 'manifest.json')


def validate_usb(client, device_id):
    if getattr(client, 'udid', None) != device_id:
        raise ProbeError('device_identity', 'USB identity differs', 'identity')
    if getattr(getattr(getattr(client, 'service', None), 'mux_device', None), 'connection_type', None) != 'USB':
        raise ProbeError('device_identity', 'USB transport identity missing/different', 'identity')
    if getattr(client, 'paired', None) is not True:
        raise ProbeError('existing_trust_required', 'Existing USB trust required; pairing not attempted', 'identity')


def normalize_service_port(value):
    """Finite exact inputs only; never use coercion on bool/float/arbitrary objects."""
    if type(value) is int:
        port = value
    elif type(value) is str and re.fullmatch(r'[0-9]{1,64}', value) is not None:
        port = int(value, 10)
    else:
        raise ProbeError('service_port_invalid', 'RSD DVT Port must be int or 1..64 ASCII decimal digits', 'identity')
    if not 1 <= port <= 65535:
        raise ProbeError('service_port_invalid', 'RSD DVT Port outside 1..65535', 'identity')
    return port


def service_port_diagnostic(present, value):
    kind = type(value)
    result = {'raw_present': present, 'raw_type': kind.__module__[:128] + '.' + kind.__name__[:128],
              'normalized': None, 'status': 'not_validated'}
    if kind in (str, bytes):
        result['raw_length'] = len(value)
        result['raw_length_units'] = 'characters' if kind is str else 'bytes'
        if len(value) > 8192:
            result['raw_value'] = {'omitted': True, 'reason': 'raw_length_budget'}
            return result
    try:
        result['raw_value'] = typed(value)
    except Exception as exc:
        # Invalid/over-budget objects are never coerced or stringified for diagnostics.
        result['raw_value'] = {'omitted': True, 'reason': getattr(exc, 'code', 'raw_encoding_unsupported')}
    return result


def validate_provider(provider, config, identity_anchor=None, *, diagnostics=None):
    client = provider.lockdown
    if config['transport']['kind'] == 'usb':
        validate_usb(client, config['device_id'])
    else:
        if identity_anchor is None:
            raise ProbeError('identity_anchor', 'Existing trusted USB anchor required for RSD', 'identity')
        validate_usb(identity_anchor, config['device_id'])
        peer = getattr(client, 'peer_info', {})
        props = peer.get('Properties', {})
        services = peer.get('Services', {})
        if getattr(client, 'udid', None) != config['device_id'] or props.get('UniqueDeviceID') != config['device_id']:
            raise ProbeError('device_identity', 'RSD identity differs', 'identity')
        values = identity_anchor.all_values
        for remote, usb in (('OSVersion', 'ProductVersion'), ('BuildVersion', 'BuildVersion'), ('ProductType', 'ProductType')):
            if type(props.get(remote)) is not str or not props[remote] or props[remote] != values.get(usb):
                raise ProbeError('device_identity', 'RSD/USB version/build/product mismatch: ' + remote, 'identity')
        port_info = diagnostics if diagnostics is not None else {}
        port_info.clear()
        service_name = 'com.apple.instruments.dtservicehub'
        port_info.update(service=service_name, status='service_missing', normalized=None)
        if type(services) is not dict or service_name not in services:
            raise ProbeError('service_missing', 'RSD DVT service not advertised', 'identity')
        service = services[service_name]
        if type(service) is not dict:
            port_info.update(status='service_invalid', service_entry_type=type(service).__name__[:128])
            raise ProbeError('service_invalid', 'RSD DVT service entry must be a mapping', 'identity')
        port_info.update(service_port_diagnostic('Port' in service, service.get('Port')))
        port_info['status'] = 'service_port_invalid'
        if 'Port' not in service:
            raise ProbeError('service_port_invalid', 'RSD DVT service Port field missing', 'identity')
        port_info['normalized'] = normalize_service_port(service['Port'])
        port_info['status'] = 'validated'
    # This accesses the already-live connection; never call connect() on a borrowed DVT.
    if provider.dtx is None:
        raise ProbeError('provider_not_live', 'Already connected provider required', 'identity')


async def open_provider(config, resources, *, diagnostics=None):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    anchor = await create_using_usbmux(serial=config['device_id'], connection_type='USB', autopair=False, pair_timeout=0)
    resources.append(('usb', anchor))
    validate_usb(anchor, config['device_id'])
    client = anchor
    if config['transport']['kind'] == 'rsd':
        from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
        route = config['transport']
        client = RemoteServiceDiscoveryService((route['host'], route['port']))
        resources.append(('rsd', client))
        await client.connect()
        # Validate before opening DVT, even if it will subsequently fail.
        validate_provider(types.SimpleNamespace(lockdown=client, dtx=True), config, anchor, diagnostics=diagnostics)
    provider = DvtProvider(client)
    resources.append(('dvt', provider))
    await provider.connect()
    validate_provider(provider, config, anchor, diagnostics=diagnostics)
    return provider


def service_class(inbox, limits, acquired=None):
    """Only the new channel instance is bounded/serialized, never SDK classes globally."""
    from pymobiledevice3.dtx import dtx_on_dispatch, dtx_on_notification, dtx_on_data
    from pymobiledevice3.dtx.message import DTXMessageType
    from pymobiledevice3.services.dvt.instruments.notifications import NotificationsService

    class AdmissionQueue(asyncio.Queue):
        def put_nowait(self, message):
            if inbox.deadline is not None and time.monotonic() >= inbox.deadline:
                inbox.accepting = False
                inbox.ready.set()
            if not inbox.accepting:
                inbox.sdk_stats['after_stop'] += 1
                return
            size = len(message.aux_data) + len(message.payload_data)
            if size > limits.message_bytes or self.full() or inbox.sdk_stats['queued_bytes']+size > min(limits.sdk_queue_bytes, limits.event_bytes):
                inbox.fail(ProbeError('sdk_admission_budget', 'Owned channel queue/wire message exceeds limit', 'sdk_queue'))
                inbox.omitted += 1
                inbox.sdk_stats['rejected'] += 1
                return
            message._app_state_admission_host = host_clock()
            super().put_nowait(message)
            inbox.sdk_stats['admitted'] += 1
            inbox.sdk_stats['queued_bytes'] += size
            inbox.sdk_stats['peak_messages'] = max(inbox.sdk_stats['peak_messages'], self.qsize())
            inbox.sdk_stats['peak_bytes'] = max(inbox.sdk_stats['peak_bytes'], inbox.sdk_stats['queued_bytes'])

        def get_nowait(self):
            message = super().get_nowait()
            inbox.sdk_stats['queued_bytes'] -= len(message.aux_data)+len(message.payload_data)
            inbox.sdk_stats['dequeued'] += 1
            return message

    async def serial_reader(channel):
        try:
            while not channel._closed:
                message = await channel._queue.get()
                inbox.sdk_stats['dispatched'] += 1
                wall_observation(inbox.wall, 'sdk_queue_wait_wall', time.perf_counter_ns()-message._app_state_admission_host['perf_counter_ns'])
                decode_start = time.perf_counter_ns()
                # Force strict lazy decoding before SDK's handlers can turn a decode error into None.
                if message.type not in (DTXMessageType.DATA, DTXMessageType.BARRIER):
                    try:
                        payload = message.payload
                    except Exception as exc:
                        raise ProbeError('payload_decode', 'DTX payload decode failed: ' + type(exc).__name__, 'dispatch') from exc
                    if message._payload_decoded_exception is not None:
                        raise ProbeError('payload_decode', 'DTX payload decode failed', 'dispatch')
                    if message.type == DTXMessageType.DISPATCH and type(payload) is not str:
                        raise ProbeError('selector_type', 'DISPATCH selector is not a string', 'dispatch')
                decoded_aux = message.aux
                wall_since(inbox.wall, 'sdk_decode_wall', decode_start)
                aux_start = time.perf_counter_ns()
                typed_aux = typed(decoded_aux)
                wall_since(inbox.wall, 'typed_aux_wall', aux_start)
                inbox.dtx_context = {'message_type': int(message.type), 'identifier': message.identifier,
                                     'channel_code': message.channel_code, 'conversation_index': message.conversation_index,
                                     'flags': message.flags, 'transport_flags': int(message.transport_flags),
                                     'host_channel_admission': getattr(message, '_app_state_admission_host', None),
                                     'decoded_aux': typed_aux}
                dispatch_start = time.perf_counter_ns()
                await channel._handle_message(message)
                wall_since(inbox.wall, 'dispatch_callback_wall', dispatch_start)
                inbox.dtx_context = None
                if message.type == DTXMessageType.ERROR:
                    inbox.fail(ProbeError('remote_error_notification', 'Remote ERROR received; inspect saved typed payload', 'dispatch'))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            inbox.fail(exc if isinstance(exc, ProbeError) else ProbeError('channel_decode', 'Owned channel dispatch failed: ' + type(exc).__name__, 'dispatch'))
        finally:
            channel._shutdown('app-state serial reader stopped')

    class AppStateService(NotificationsService):
        def __init__(self, ctx):
            super().__init__(ctx)
            self._channel._queue = AdmissionQueue(maxsize=min(limits.sdk_queue, limits.messages))
            self._channel._reader_loop = types.MethodType(serial_reader, self._channel)
            if acquired is not None:
                acquired(self)

        @dtx_on_dispatch
        async def _on_dispatch(self, selector, *args):
            inbox.offer('dispatch', selector, tuple(args))

        @dtx_on_notification
        async def _on_notification(self, payload):
            inbox.offer('notification', None, payload)

        @dtx_on_data
        async def _on_data(self, payload):
            inbox.offer('data', None, payload)

        def on_closed(self, reason=''):
            inbox.closed = True
            inbox.close_reason = reason[:512] if type(reason) is str else 'non_string_close_reason'
            inbox.ready.set()
            super().on_closed(reason)

    return AppStateService


class SDKSession:
    def __init__(self, provider, inbox, limits):
        self.provider, self.inbox, self.limits = provider, inbox, limits
        self.service = None
        self.enable_attempted = False

    async def start(self):
        cls = service_class(self.inbox, self.limits, lambda service: setattr(self, 'service', service))
        self.service = await self.provider.dtx.open_channel(cls)
        self.enable_attempted = True
        await self.service.set_application_state_notifications_enabled_(True)

    async def disable(self):
        if self.service is not None and self.enable_attempted:
            await self.service.set_application_state_notifications_enabled_(False)

    async def close_channel(self):
        if self.service is not None:
            await self.provider.dtx.cancel_channel(self.service._channel)


async def run_capture(config, *, provider=None, identity_anchor=None, emit=None, stop_event=None,
                      session_factory=SDKSession, journal_factory=Journal, contract_checker=verify_sdk,
                      provider_opener=None, precreated=False):
    limits = validate(config)
    output = Path(config['output']).resolve()
    if precreated:
        if not output.is_dir() or any(output.iterdir()):
            raise ValueError('Parent-owned output must be empty')
    else:
        output.mkdir(exist_ok=False)
    inbox = Inbox(limits)
    resources = []
    journal = session = None
    io_job = None
    inflight_record = None
    capture_start = None
    manifest = {**describe(), 'mode': 'capture', 'status': 'running', 'sdk_imported': 'unknown',
                'device_commands': 'unknown', 'review': config['review'], 'limits': vars(limits),
                'target': {'app_id': config['app_id'], 'pid': config.get('pid'), 'binding': 'unknown'},
                'device_id': config['device_id'], 'transport_kind': config['transport']['kind'],
                'provider_ownership': 'borrowed' if provider is not None else 'owned',
                'error': None, 'cleanup_errors': [], 'cleanup': [], 'start_host': host_clock(),
                'confirmed': {'records': 0, 'event_bytes': 0, 'index_bytes': 0},
                'support': 'supported_unknown', 'target_identity_in_notifications': 'unknown_pending_raw_review',
                'raw_state_meaning': 'unknown', 'device_time_fields': 'unknown_pending_raw_review',
                'remote_subscription_disabled': 'unknown', 'remote_resources_released': 'unknown',
                'initial_notification_phase': 'unknown_burst_or_transition_not_inferred',
                'source_buffering': {'sdk_channel_messages': min(limits.sdk_queue, limits.messages),
                                     'sdk_channel_bytes': min(limits.sdk_queue_bytes, limits.event_bytes),
                                     'pending_encoded_messages': min(limits.pending_messages, limits.messages),
                                     'pending_encoded_bytes': min(limits.pending_bytes, limits.event_bytes), 'dispatch_tasks': 1,
                                     'upstream_fragment_buffer': 'SDK up to 100 partial messages/30MiB before this gate'}}
    port_diagnostics = None
    def publish(value):
        if emit:
            started = time.perf_counter_ns()
            try:
                emit(value)
            finally:
                wall_since(inbox.wall, 'emit_callback_wall', started)
    if config['transport']['kind'] == 'rsd':
        port_diagnostics = manifest['rsd_service_port'] = {'status': 'not_inspected', 'normalized': None}
    write_manifest(output, manifest)
    try:
        journal = journal_factory(output)
        manifest['sdk_contract'] = contract_checker()
        synthetic = manifest['sdk_contract'].get('synthetic') is True
        manifest['real_device_validation'] = 'synthetic_only' if synthetic else 'not_asserted_by_capture'
        manifest['sdk_imported'] = not synthetic
        setup_deadline = time.monotonic() + limits.setup_s
        if provider is None:
            manifest['device_commands'] = not synthetic
            opening = (open_provider(config, resources, diagnostics=port_diagnostics) if provider_opener is None
                       else provider_opener(config, resources))
            provider = await bounded(opening, max(.001, setup_deadline-time.monotonic()), 'transport_open')
        else:
            validate_provider(provider, config, identity_anchor, diagnostics=port_diagnostics)
            manifest['device_commands'] = not synthetic
        session = session_factory(provider, inbox, limits)
        remaining_setup = setup_deadline-time.monotonic()
        if remaining_setup <= 0:
            raise ProbeError('timeout', 'Shared setup deadline exceeded before subscription', 'subscribe')
        await bounded(session.start(), remaining_setup, 'subscribe')
        capture_start = time.monotonic()
        inbox.deadline = capture_start + limits.duration_s
        manifest['capture_start_host'] = host_clock()
        write_manifest(output, manifest)
        publish({'kind': 'capture_started', 'host': manifest['capture_start_host'], 'duration_s': limits.duration_s})
        while True:
            if stop_event is not None and stop_event.is_set():
                manifest['status'], manifest['stop_reason'] = 'stopped', 'user_stop'
                break
            if inbox.error:
                manifest['error'] = inbox.error
                manifest['status'], manifest['stop_reason'] = 'failed', 'notification_error'
                break
            if time.monotonic() - capture_start >= limits.duration_s:
                manifest['status'], manifest['stop_reason'] = 'completed', 'duration_limit'
                break
            if inbox.pending:
                record, raw = inbox.pop()
                inflight_record = record
                io_job = asyncio.create_task(asyncio.to_thread(journal.append, record, raw))
                while not io_job.done():
                    if inbox.error or time.monotonic() >= inbox.deadline or (stop_event is not None and stop_event.is_set()):
                        break
                    await asyncio.wait((io_job,), timeout=min(.02, max(.001, inbox.deadline-time.monotonic())))
                if not io_job.done():
                    continue  # Top-level stop/deadline/error handling; keep this single writer for bounded settlement.
                ref = io_job.result()
                io_job = None
                inflight_record = None
                manifest['confirmed'] = {'records': journal.rows, 'event_bytes': journal.offset, 'index_bytes': journal.index_bytes}
                publish({'kind': 'notification', 'record': record, 'confirmed_ref': ref})
                continue
            if inbox.closed:
                raise ProbeError('source_closed', 'Notification channel closed before deadline')
            try:
                await asyncio.wait_for(inbox.ready.wait(), min(.05, max(.001, limits.duration_s-(time.monotonic()-capture_start))))
            except TimeoutError:
                pass
    except asyncio.CancelledError:
        manifest['status'], manifest['stop_reason'] = 'cancelled', 'task_cancelled'
        manifest['error'] = {'code': 'cancelled', 'stage': 'capture', 'type': 'CancelledError', 'message': 'Caller cancelled capture'}
    except Exception as exc:
        manifest['status'], manifest['stop_reason'], manifest['error'] = 'failed', 'exception', error_info(exc)
    finally:
        inbox.accepting = False
        manifest['capture_end_host'] = host_clock()
        if capture_start is not None:
            manifest['capture_elapsed_s'] = time.monotonic()-capture_start
        manifest['capture_stop_reason'] = manifest.get('stop_reason')
        cleanup_deadline = time.monotonic() + limits.cleanup_s
        async def cleanup(name, action):
            remaining = cleanup_deadline-time.monotonic()
            if remaining <= 0:
                manifest['cleanup_errors'].append({'code': 'cleanup_deadline', 'stage': name})
                return
            try:
                await bounded(action(), min(limits.close_s, remaining), name)
                manifest['cleanup'].append({'stage': name, 'local_call': 'returned', 'remote_acknowledged': False})
            except BaseException as exc:
                manifest['cleanup_errors'].append(error_info(exc, name))
                if isinstance(exc, asyncio.CancelledError):
                    manifest['status'], manifest['stop_reason'] = 'cancelled', 'task_cancelled_during_cleanup'
                    if manifest['error'] is None:
                        manifest['error'] = error_info(exc, name)
        if session is not None:
            await cleanup('disable_application_state', session.disable)
            await cleanup('cancel_owned_channel', session.close_channel)
        for name, resource in reversed(resources):
            await cleanup('close_' + name, resource.close)
        # One writer only; settle its in-flight fsync before draining/closing.
        drain_deadline = time.monotonic() + limits.drain_s
        try:
            if io_job is not None:
                ref = await bounded(asyncio.shield(io_job), max(.001, drain_deadline-time.monotonic()), 'settle_persist')
                io_job = None
                publish({'kind': 'notification', 'record': inflight_record, 'confirmed_ref': ref})
                inflight_record = None
            while journal is not None and inbox.pending and time.monotonic() < drain_deadline:
                record, raw = inbox.pop()
                inflight_record = record
                io_job = asyncio.create_task(asyncio.to_thread(journal.append, record, raw))
                ref = await bounded(asyncio.shield(io_job), max(.001, drain_deadline-time.monotonic()), 'drain_prefix')
                io_job = None
                inflight_record = None
                publish({'kind': 'notification', 'record': record, 'confirmed_ref': ref})
        except BaseException as exc:
            manifest['cleanup_errors'].append(error_info(exc, 'persist_prefix'))
        journal_settled = io_job is None or io_job.done()
        if journal is not None and journal_settled:
            manifest['confirmed'] = {'records': journal.rows, 'event_bytes': journal.offset, 'index_bytes': journal.index_bytes}
            try:
                journal.close()
            except BaseException as exc:
                manifest['cleanup_errors'].append(error_info(exc, 'journal_close'))
        elif io_job is not None:
            manifest['cleanup_errors'].append({'code': 'persist_unsettled', 'stage': 'journal_close', 'message': 'Writer left open for parent shutdown; inspect confirmed index'})
        manifest['counts'] = {'callbacks_seen': inbox.seen, 'accepted': inbox.accepted, 'omitted': inbox.omitted,
                              'unwritten_pending': len(inbox.pending), 'peak_pending_messages': inbox.peak_messages,
                              'peak_pending_bytes': inbox.peak_bytes,
                              'accepted_not_confirmed': inbox.accepted-manifest['confirmed']['records'],
                              'after_stop_callbacks': inbox.after_stop_callbacks}
        manifest['sdk_queue_counts'] = {**inbox.sdk_stats,
            'discarded_before_dispatch': inbox.sdk_stats['dequeued']-inbox.sdk_stats['dispatched']}
        manifest['phase_wall'] = {'units': 'host_perf_counter_ns_wall_not_CPU', 'nested_stages_overlap': True,
            'callback_and_queue': inbox.wall,
            'journal': journal.wall if journal is not None and journal_settled else {'status': 'unsettled_not_snapshotted'},
            'storage_includes_initial_watermark': True, 'sample_storage': 'finite_aggregate_only_no_per_stage_disk_writes'}
        if manifest['counts']['accepted_not_confirmed']:
            manifest['cleanup_errors'].append({'code': 'prefix_incomplete', 'stage': 'persist_prefix',
                'message': 'Accepted notifications remain unconfirmed after bounded settlement'})
            if manifest['status'] in ('completed', 'stopped'):
                manifest['status'], manifest['stop_reason'] = 'partial', 'prefix_incomplete'
        manifest['channel_close_reason'] = inbox.close_reason
        manifest['sdk_imported'] = any(name.startswith('pymobiledevice3') for name in sys.modules)
        if manifest['error'] is None and inbox.error is not None:
            manifest['error'] = inbox.error
            manifest['status'] = 'failed'
        if manifest['cleanup_errors'] and manifest['status'] == 'completed':
            manifest['status'] = 'failed'
            manifest['stop_reason'] = 'cleanup_error'
        manifest['support'] = ('notifications_observed_semantics_unknown' if manifest['confirmed']['records'] else
            'supported_unknown/no_notifications' if manifest['status']=='completed' else
            'supported_unknown/observation_failed_or_stopped')
        manifest['end_host'] = host_clock()
        write_manifest(output, manifest)
    return manifest


def recover_prefix(output):
    """Validate only the persisted watermark, never promote a complete but uncommitted tail."""
    rows = offset = index_bytes = 0
    mark = None
    try:
        with (output / 'committed.json').open('rb') as stream:
            blob = stream.read(4097)
        if len(blob) > 4096:
            raise ValueError('watermark size')
        mark = json.loads(blob)
        if any(type(mark.get(key)) is not int or not 0 <= mark[key] <= bound for key, bound in
               (('records', 256), ('event_bytes', 704*1024), ('index_bytes', 128*1024))):
            raise ValueError('watermark bounds')
        with (output / 'confirmed.jsonl').open('rb') as index, (output / 'notifications.jsonl').open('rb') as events:
            for _ in range(mark['records']):
                line = index.readline(2048)
                if not line:
                    break
                if not line.endswith(b'\n'):
                    break
                ref = json.loads(line)
                if ref['seq'] != rows+1 or ref['offset'] != offset or type(ref['length']) is not int or not 0 < ref['length'] <= 64*1024:
                    break
                if offset+ref['length'] > mark['event_bytes'] or index_bytes+len(line) > mark['index_bytes']:
                    break
                raw = events.read(ref['length'])
                if len(raw) != ref['length'] or hashlib.sha256(raw).hexdigest() != ref['sha256']:
                    break
                rows += 1
                offset += ref['length']
                index_bytes += len(line)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {'records': rows, 'event_bytes': offset, 'index_bytes': index_bytes,
            'watermark_fully_verified': mark is not None and all(type(mark.get(k)) is int and mark[k] == value
                for k, value in (('records', rows), ('event_bytes', offset), ('index_bytes', index_bytes))),
            'basis': 'persisted_watermark_limited_index_and_event_SHA_after_worker_exit'}


def _worker(config, results):
    try:
        manifest = asyncio.run(run_capture(config, precreated=True, emit=lambda value: print(json.dumps(value, ensure_ascii=False), flush=True)))
        results.put({'status': manifest['status'], 'manifest': 'manifest.json'})
    except BaseException as exc:
        results.put({'status': 'failed', 'error': error_info(exc, 'worker')})


def run_with_parent_deadline(config):
    validate(config)
    started = time.monotonic()
    output = Path(config['output']).resolve()
    output.mkdir(exist_ok=False)
    results = process = None
    receipt = {'schema': SCHEMA, 'status': 'failed', 'error': None, 'remote_resources_released': 'unknown'}
    result = None
    launched = False
    try:
        ctx = multiprocessing.get_context('spawn')
        results = ctx.Queue(maxsize=1)
        process = ctx.Process(target=_worker, args=(config, results), name='ios-app-state-probe')
        process.start()
        launched = True
        # Reserve one second of the 45s parent budget for termination/reaping.
        while time.monotonic()-started < PARENT_DEADLINE_S-1:
            try:
                result = results.get(timeout=.05)
                break
            except queue.Empty:
                if not process.is_alive():
                    break
        if result is None:
            receipt['error'] = {'code': 'parent_deadline_or_worker_exit', 'stage': 'parent'}
        else:
            receipt.update(result)
    except BaseException as exc:
        receipt['error'] = error_info(exc, 'parent')
    finally:
        if launched:
            process.join(.1)
            if process.is_alive():
                process.terminate()
                process.join(.25)
            if process.is_alive():
                process.kill()
                process.join(.25)
            receipt['worker_exitcode'] = process.exitcode
            if process.exitcode not in (None, 0):
                receipt['status'] = 'failed'
                if receipt['error'] is None:
                    receipt['error'] = {'code': 'worker_exit_nonzero', 'stage': 'parent'}
            if process.is_alive():
                receipt['error'] = {'code': 'worker_not_reaped', 'stage': 'parent'}
                receipt['status'] = 'failed'
        if results is not None:
            results.close()
    receipt['confirmed'] = recover_prefix(output) if not launched or not process.is_alive() else {'basis': 'worker_still_alive_unknown'}
    if receipt['status'] in ('completed', 'stopped') and not receipt['confirmed'].get('watermark_fully_verified'):
        receipt['status'] = 'failed'
        receipt['error'] = {'code': 'confirmed_prefix_integrity', 'stage': 'parent'}
    receipt['elapsed_s'] = time.monotonic()-started
    receipt['device_commands'] = 'unknown' if launched else False
    with (output / 'parent-result.json').open('xb') as stream:
        stream.write(encode(receipt))
        stream.flush()
        os.fsync(stream.fileno())
    return receipt
