"""Bounded ActivityTrace feasibility evidence; App frame attribution is never inferred."""
import asyncio
import base64
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import math
import multiprocessing
import os
from pathlib import Path
import queue
import re
import time

SCHEMA = 'perfcollectios-activity-frame-probe-v1'
SDK_VERSION = '11.32.0'
PARENT_DEADLINE_S = 45
SDK_FILES = {
    'services/dvt/instruments/activity_trace_tap.py': 'd2e5b7dfab68fcbdb5ccc1d2c28fca1dbabdbd5c8f97631bdc6ba0f953c3d431',
    'services/dvt/instruments/tap.py': 'b4b235cadee367e48db4ce144ed9117d1023c03a1dc4179d7ce6f8cb68dd3b46',
    'dtx/channel.py': '04d6ace2637e4fd8e6a3985fbf23a9ef60bbbab85872d7da564d21f8a55ffbc1',
    'dtx/connection.py': '55c950c77f72d80a122244e9c7e17d8dc17f8a7eb115d4b53d0594dd9c5a94a4',
    'dtx/_reader.py': '4efe090684d44e57b6d482c93753f3b57e1ebeec6cefb898bca305380a0cbb86',
    'dtx/service.py': '291e2b63327a6e23d863b4edea9f745c9c7fa5d4f70f93fe284d708e80e35192',
}
SYMBOL_FIELDS = ('message_type', 'event_type', 'name', 'subsystem', 'category')
PRIVATE_FIELDS = ('format_string', 'message', 'sender_image_path')
CANDIDATE_RE = re.compile(r'frame|animat|drawable|present|render', re.IGNORECASE)


class ProbeError(Exception):
    def __init__(self, code, reason, *, stage=None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.stage = stage


@dataclass(frozen=True)
class Limits:
    duration_s: float = 10
    message_bytes: int = 1024**2
    total_bytes: int = 16 * 1024**2
    rows: int = 4096
    string_bytes: int = 1024
    parser_stack: int = 4096
    parser_tables: int = 256
    receive_queue: int = 2
    service_queue: int = 2
    close_s: float = 2
    overall_s: float = 40
    pending_messages: int = 16
    pending_bytes: int = 2 * 1024**2
    messages: int = 4096
    queue_wait_s: float = .25
    parser_string_bytes: int = 8192
    event_batch_rows: int = 32
    event_batch_bytes: int = 64 * 1024
    event_batch_s: float = .05
    index_bytes: int = 8 * 1024**2
    event_bytes: int = 16 * 1024**2

    def __post_init__(self):
        for name, upper in (('duration_s', 10), ('close_s', 2), ('overall_s', 40), ('queue_wait_s', .25), ('event_batch_s', .05)):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
                raise ValueError(name + ' outside finite bounds')
        for name, upper in (('message_bytes', 1024**2), ('total_bytes', 16 * 1024**2),
                            ('rows', 4096), ('string_bytes', 1024), ('parser_stack', 4096),
                            ('parser_tables', 256), ('pending_messages', 16),
                            ('pending_bytes', 2 * 1024**2), ('messages', 4096), ('parser_string_bytes',8192),
                            ('event_batch_rows',32), ('event_batch_bytes',64*1024),
                            ('index_bytes',8*1024**2), ('event_bytes',16*1024**2)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError(name + ' outside integer bounds')
        if self.receive_queue != 2 or self.service_queue != 2:
            raise ValueError('SDK queue bounds are fixed at 2')


def describe():
    return {
        'schema': SCHEMA,
        'default_mode': 'describe',
        'sdk_imported': False,
        'device_commands': False,
        'network_calls': False,
        'capture_requires': ['--execute', '--allow-all-process', '--review', '--app', '--pid'],
        'channel': 'com.apple.instruments.server.services.activitytracetap',
        'request_scope': 'all_device_processes_sdk_has_no_reviewed_target_pid_filter',
        'raw_data': 'original_DTX_DATA_bytes_only',
        'plist_notifications': 'decoded_only_never_relabelled_as_DTX_raw',
        'http_archive': False,
        'injection': False,
        'debug_attach': False,
        'callstacks': False,
        'automatic_retry': False,
        'automatic_tunnel': False,
        'limits': vars(Limits()),
        'hard_process_deadline_s': PARENT_DEADLINE_S,
        'target_process_instance': 'unknown',
        'target_exit_observed': 'unknown',
        'pid_reuse_observed': 'unknown',
        'render_owner': 'unknown',
        'attribution_usable': False,
        'app_fps': 'not_proven',
        'real_device_validation': 'not_tested',
    }


def verify_sdk_contract():
    """Read pinned local files only; no SDK import or device operation."""
    try:
        dist = importlib.metadata.distribution('pymobiledevice3')
    except importlib.metadata.PackageNotFoundError as exc:
        raise ProbeError('sdk_missing', 'pymobiledevice3 is not installed', stage='sdk_contract') from exc
    if dist.version != SDK_VERSION:
        raise ProbeError('unsupported_sdk', 'Pinned pymobiledevice3 version differs', stage='sdk_contract')
    checked = []
    for relative, expected in SDK_FILES.items():
        path = Path(dist.locate_file('pymobiledevice3/' + relative))
        with path.open('rb') as stream:
            raw = stream.read(1024**2 + 1)
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            raise ProbeError('unsupported_sdk', 'Pinned SDK source differs: ' + relative, stage='sdk_contract')
        checked.append({'module': relative, 'bytes': len(raw), 'sha256': actual, 'status': 'matched'})
    return {'sdk_version': SDK_VERSION, 'sdk_imported': False, 'device_commands': False, 'source_checks': checked}


def validate_capture(config, *, owned=False):
    required = ('execute', 'allow_all_process', 'review', 'app_id', 'pid', 'output', 'transport')
    if any(key not in config for key in required) or config['execute'] is not True or config['allow_all_process'] is not True:
        raise ValueError('capture requires explicit execution and all-process authorization')
    if type(config['review']) is not str or not 8 <= len(config['review']) <= 512:
        raise ValueError('review reference must contain 8..512 characters')
    if type(config['app_id']) is not str or not re.fullmatch(r'[A-Za-z0-9.-]{1,255}', config['app_id']):
        raise ValueError('invalid app identifier')
    if type(config['pid']) is not int or not 1 <= config['pid'] <= 2**31 - 1:
        raise ValueError('pid must be a positive int32')
    transport = config['transport']
    allowed = ('usb', 'rsd', 'network', 'remote_pairing') if owned else ('usb', 'rsd')
    if type(transport) is not dict or transport.get('kind') not in allowed:
        raise ValueError('one explicit transport supported by this capture entry is required')
    if transport['kind'] in ('usb', 'network', 'remote_pairing'):
        if type(transport.get('serial')) is not str or not transport['serial'].strip():
            raise ValueError('Selected transport requires an explicit device serial')
    elif (type(transport.get('host')) is not str or not transport['host']
          or type(transport.get('port')) is not int or not 1 <= transport['port'] <= 65535):
        raise ValueError('RSD requires an explicit host and port; no tunnel is created')


def _json(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _host_time():
    return datetime.now(timezone.utc).isoformat()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _native_value(value, limits, depth=0):
    if depth > 8:
        raise ProbeError('budget_exceeded', 'Native field nesting exceeded', stage='summarize')
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else repr(value)
    if type(value) is bytes:
        if len(value) > limits.string_bytes:
            raise ProbeError('budget_exceeded', 'Native string/bytes budget exceeded', stage='summarize')
        return {'type': 'bytes', 'length': len(value), 'hex': value.hex()}
    if type(value) is str:
        raw = value.encode('utf-8')
        if len(raw) > limits.string_bytes:
            raise ProbeError('budget_exceeded', 'Native string budget exceeded', stage='summarize')
        return value
    if type(value) in (list, tuple):
        if len(value) > 64:
            raise ProbeError('budget_exceeded', 'Native field item budget exceeded', stage='summarize')
        return [_native_value(item, limits, depth + 1) for item in value]
    if type(value) is dict:
        if len(value) > 64:
            raise ProbeError('budget_exceeded', 'Native field mapping budget exceeded', stage='summarize')
        return {str(key)[:128]: _native_value(item, limits, depth + 1) for key, item in value.items()}
    return {'unsupported_type': type(value).__module__ + '.' + type(value).__qualname__}


def _private_shape(value):
    if value is None:
        return {'present': False, 'content': 'not_recorded'}
    if type(value) is str:
        raw = value.encode('utf-8')
    elif type(value) is bytes:
        raw = value
    else:
        return {'present': True, 'type': type(value).__name__, 'content': 'not_recorded'}
    return {'present': True, 'length': len(raw), 'sha256': _digest(raw), 'content': 'not_recorded'}


def _time_mapping_from_decoded(payload):
    if type(payload) is not dict or payload.get('notice') != 'Time Mapping':
        return None
    try:
        info = payload['info']
        values = {
            'mach_continuous': info['DTActivityTraceTapDeviceMachContinuousTimeKey'],
            'since1970': info['DTActivityTraceTapDeviceTimeIntervalSince1970Key'],
            'numerator': info['DTActivityTraceTapDeviceMachTimebaseNumeratorKey'],
            'denominator': info['DTActivityTraceTapDeviceMachTimebaseDenominatorKey'],
        }
    except (KeyError, TypeError):
        return None
    if type(values['mach_continuous']) is not int or type(values['numerator']) is not int or type(values['denominator']) is not int:
        return None
    if type(values['since1970']) not in (int, float) or not math.isfinite(values['since1970']):
        return None
    if values['numerator'] <= 0 or values['denominator'] <= 0:
        return None
    return values


def _time_mapping_from_raw(values):
    if values is None:
        return None
    continuous, since1970, numerator, denominator = values
    return {'mach_continuous': continuous, 'since1970': since1970,
            'numerator': numerator, 'denominator': denominator}


def _summarize_row(row, native, seq, raw_ref, mapping_ref, target_pid, limits):
    if not is_dataclass(row):
        raise ProbeError('parse_error', 'SDK row is not a dataclass', stage='summarize')
    names = [item.name for item in fields(row)]
    result = {
        'schema': 'activity-row-summary-v1',
        'message_seq': seq,
        'raw_ref': raw_ref,
        'time_mapping_ref': mapping_ref,
        'clock_conversion': 'not_performed_raw_native_time_only',
        'observed_fields': names,
        'field_shapes': {},
        'target_pid_match': None,
        'process_instance': 'unknown',
        'target_exit_observed': 'unknown',
        'pid_reuse_observed': 'unknown',
        'render_owner': 'unknown',
        'app_fps': 'not_proven',
    }
    symbols = {}
    for name in names:
        value = getattr(row, name)
        result['field_shapes'][name] = _private_shape(value) if name in PRIVATE_FIELDS else {
            'type': type(value).__name__,
            'length': len(value) if type(value) in (bytes, str, list, tuple) else None,
        }
        if name in SYMBOL_FIELDS:
            symbols[name] = _native_value(value, limits)
        elif name in ('process', 'thread'):
            result[name] = value if type(value) is int else None
        elif name == 'time':
            result['raw_time'] = _native_value(value, limits)
        elif name == 'device_time':
            result['sdk_device_time_ignored'] = True
    result['symbols'] = symbols
    result['native_field_presence'] = {name: 'observed' if name in native else 'missing'
                                       for name in ('process', 'thread')}
    result['native_process_before_sdk_coercion'] = _native_value(native.get('process'), limits)
    result['native_thread_before_sdk_coercion'] = _native_value(native.get('thread'), limits)
    process = result.get('process')
    if process is not None:
        result['target_pid_match'] = process == target_pid
        if process == target_pid:
            result['target_pid_match_reason'] = 'pid_field_match_only_not_process_instance'
    lexical = ' '.join(value for value in symbols.values() if type(value) is str)
    result['lexical_frame_candidate'] = bool(CANDIDATE_RE.search(lexical))
    if result['lexical_frame_candidate']:
        result['candidate_reason'] = 'lexical_token_only_not_frame_semantics_or_attribution'
    return result


class _Output:
    def __init__(self, output, *, precreated=False, limits=None):
        self.limits = limits or Limits()
        self.output = Path(output)
        if precreated:
            if not self.output.is_dir() or any(self.output.iterdir()):
                raise ProbeError('output_not_exclusive', 'Parent-owned output is missing or not empty', stage='output')
        else:
            self.output.mkdir(exist_ok=False)
        self.payloads = (self.output / 'payloads.bin').open('xb')
        self.index = (self.output / 'payloads.jsonl').open('xb')
        self.events = (self.output / 'events.jsonl').open('xb')
        self.offset = 0
        self.index_offset = 0
        self.event_offset = 0
        self.event_commits = 0

    def write_raw(self, seq, payload):
        digest = _digest(payload)
        self.payloads.write(payload)
        self.payloads.flush()
        os.fsync(self.payloads.fileno())
        ref = {'file': 'payloads.bin', 'seq': seq, 'offset': self.offset,
               'length': len(payload), 'sha256': digest, 'host_received_at': _host_time(),
               'identity': 'original_DTX_DATA_payload'}
        self.offset += len(payload)
        self._append_index({'seq': seq, 'kind': 'data', 'raw_ref': ref})
        return ref

    def write_decoded_notice(self, seq, payload, mapping):
        keys = []
        if type(payload) is dict:
            if len(payload) > 64:
                raise ProbeError('budget_exceeded', 'Notification key budget exceeded', stage='persist_notice')
            for key in payload:
                if type(key) is not str or len(key.encode('utf-8')) > 128:
                    raise ProbeError('budget_exceeded', 'Notification key length/type budget exceeded', stage='persist_notice')
                keys.append(key)
        record = {'seq': seq, 'kind': 'plist', 'identity': 'decoded_only_no_DTX_raw_ref',
                  'raw_ref': None, 'host_received_at': _host_time(), 'decoded_type': type(payload).__name__,
                  'keys': keys, 'time_mapping': mapping}
        self._append_index(record)
        return {'payload_index_seq': seq, 'identity': 'decoded_only_no_DTX_raw_ref'}

    def _append_index(self, record):
        raw = _json(record)
        if len(raw)>65536 or self.index_offset+len(raw)>self.limits.index_bytes:
            raise ProbeError('budget_exceeded','Durable index byte budget exceeded',stage='persist_raw')
        self.index.write(raw);self.index.flush();os.fsync(self.index.fileno())
        self.index_offset += len(raw)

    def write_events(self, events):
        raw = b''.join(_json(event) for event in events)
        if len(events)>self.limits.event_batch_rows or len(raw)>self.limits.event_batch_bytes or self.event_offset+len(raw)>self.limits.event_bytes:
            error = ProbeError('budget_exceeded','Event batch/total output budget exceeded',stage='persist_event')
            error.evidence = {'batch_rows':len(events),'batch_bytes':len(raw),'committed_event_bytes':self.event_offset,
                              'row_limit':self.limits.event_batch_rows,'batch_byte_limit':self.limits.event_batch_bytes,
                              'total_byte_limit':self.limits.event_bytes}
            raise error
        self.events.write(raw);self.events.flush();os.fsync(self.events.fileno())
        self.event_offset += len(raw);self.event_commits += 1

    def read_record(self, cursor, confirmed_bytes):
        # Read only a prefix whose index fsync has already returned. There is no
        # volatile DATA backlog linking the source to this rebuildable consumer.
        if type(cursor) is not int or type(confirmed_bytes) is not int or not 0<=cursor<confirmed_bytes<=self.index_offset:
            raise ProbeError('integrity_error','Read lies outside confirmed index prefix',stage='derive')
        with (self.output/'payloads.jsonl').open('rb') as stream:
            stream.seek(cursor)
            line = stream.readline(min(65537,confirmed_bytes-cursor))
        if not line.endswith(b'\n') or len(line)>65536:
            raise ProbeError('integrity_error','Incomplete confirmed index record',stage='derive')
        item = json.loads(line)
        payload = None
        if item['kind']=='data':
            ref = item['raw_ref']
            if ref['file']!='payloads.bin' or type(ref['offset']) is not int or ref['offset']<0 or \
                    type(ref['length']) is not int or not 0<=ref['length']<=self.limits.message_bytes:
                raise ProbeError('integrity_error','Invalid durable DATA reference',stage='derive')
            with (self.output/'payloads.bin').open('rb') as stream:
                stream.seek(ref['offset']);payload = stream.read(ref['length'])
            if len(payload)!=ref['length'] or _digest(payload)!=ref['sha256']:
                raise ProbeError('integrity_error','Durable DATA digest mismatch',stage='derive')
        elif item['kind']!='plist' or item['raw_ref'] is not None:
            raise ProbeError('integrity_error','Invalid decoded-only index record',stage='derive')
        return cursor+len(line),item,payload

    @staticmethod
    def _append(stream, record):
        stream.write(_json(record))
        stream.flush()
        os.fsync(stream.fileno())

    def manifest(self, value):
        if getattr(self,'native_manifest_bytes',None) is not None and len(_json(value))>self.native_manifest_bytes:
            raise ProbeError('summary_budget','Native manifest reserve exceeded',stage='persist_summary')
        temporary = self.output / 'manifest.json.tmp'
        temporary.write_bytes(_json(value))
        with temporary.open('r+b') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, self.output / 'manifest.json')

    def close(self):
        for stream in (self.events, self.index, self.payloads):
            stream.close()


class _Parser:
    def __init__(self, tap, limits):
        self.tap = tap
        self.limits = limits

    def parse(self, payload):
        tap = self.tap
        carry_bytes = len(tap._carry)
        tap._set_current_message(tap._carry + payload)
        tap._carry = b''
        rows = []
        try:
            for row in tap._parse():
                rows.append((row, dict(tap.probe_native)))
                if len(rows) > self.limits.rows:
                    raise ProbeError('budget_exceeded', 'Rows in one payload exceeded', stage='parse')
        except ProbeError as exc:
            exc.evidence = {**getattr(exc,'evidence',{}),'parser_cursor':tap._message.tell(),
                            'carry_prefix_bytes':carry_bytes,'offset_scope':'combined carry and current DATA; not field byte span'}
            raise
        return rows


class _CancelReplyTracking(dict):
    """Link the pinned sender's future registration to the owned cancel task."""

    def __init__(self, original):
        super().__init__(original)
        self.original = original
        self.owners = {}

    def __setitem__(self, identifier, future):
        super().__setitem__(identifier, future)
        if self.owners:
            owner = self.owners.get(asyncio.current_task())
            if owner is not None:
                owner._cancel_request = (identifier, future)


def _make_sdk_session(dvt, limits, *, python_parser=True, read_gate_wait_s=None, backpressure_snapshot=None):
    gate_wait_s=limits.queue_wait_s if read_gate_wait_s is None else read_gate_wait_s
    if type(gate_wait_s) not in (int,float) or not 0<gate_wait_s<=5:
        raise ValueError("Read gate wait must be finite and within five seconds")
    from pymobiledevice3.dtx import DTXQueue
    from pymobiledevice3.dtx.message import DTXMessageType
    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap

    class BoundedList(list):
        def __init__(self, maximum, label):
            super().__init__()
            self.maximum = maximum
            self.label = label

        def append(self, value):
            if len(self) >= self.maximum:
                raise ProbeError('budget_exceeded', self.label + ' budget exceeded', stage='parse')
            self._check_bytes(value)
            super().append(value)

        def _check_bytes(self, value):
            values = value if type(value) in (list, tuple) else (value,)
            for item in values:
                if type(item) is bytes and len(item) > limits.parser_string_bytes:
                    error = ProbeError('budget_exceeded', 'Parser byte value budget exceeded', stage='parse')
                    error.evidence = {'value_bytes':len(item),'limit':limits.parser_string_bytes}
                    raise error

    class BoundedActivityTraceTap(ActivityTraceTap):
        def __init__(self):
            super().__init__(dvt, enable_http_archive_logging=False)
            self.stack = BoundedList(limits.parser_stack, 'Parser stack')
            self.tables = BoundedList(limits.parser_tables, 'Parser table')
            self.probe_native = {}

        def _set_current_message(self, message):
            if len(message) > limits.message_bytes:
                raise ProbeError('budget_exceeded', 'Parser carry/message budget exceeded', stage='parse')
            super()._set_current_message(message)

        def _handle_table_reset(self, word):
            super()._handle_table_reset(word)
            self.stack = BoundedList(limits.parser_stack, 'Parser stack')

        def _handle_end_row(self, word):
            table = self.tables[word & 0xFF]
            row = self.stack[-len(table.columns):]
            native = {}
            for name in ('process', 'thread'):
                if name in table.columns:
                    index = table.columns.index(name)
                    if index < len(row):
                        native[name] = row[index]
            self.probe_native = native
            return super()._handle_end_row(word)

    class RawQueue(DTXQueue):
        def __init__(self):
            super().__init__(maxsize=limits.service_queue)
            self.probe_closed = False

        def shutdown(self, immediate=False):
            self.probe_closed = True
            try:
                super().shutdown(immediate=False)
            except asyncio.QueueFull:
                pass

        async def get(self):
            if self.probe_closed and self.empty():
                raise EOFError('ActivityTrace queue closed after buffered prefix')
            return await super().get()

    class Session:
        def __init__(self):
            self._owned_provider = dvt
            self.prepare_attempted = False
            self.prepare_error = None
            self.tap = BoundedActivityTraceTap()
            self.service = None
            self.parser = _Parser(self.tap, limits) if python_parser else None
            self.source_error = None
            self.connection = None
            self.source_waits = 0
            self.read_gate_wait_s=gate_wait_s
            self.closed = False
            self.closing = False
            self.supports_stop_tail = True
            self.stop_trace = []
            self.stop_trace_omitted = 0
            self._cancel_request = None
            self._cancel_reply_fenced = False
            self._cancel_reply_observation = None
            self.stop_integrity = {'status':'not_started','remote_resource_cleanup':'unknown'}

        def trace_stop(self, phase, **fields):
            self.stop_phase=phase
            event={'phase':phase,'host_monotonic_ns':time.monotonic_ns(),'host_perf_counter_ns':time.perf_counter_ns(),**fields}
            if len(self.stop_trace)<16:self.stop_trace.append(event)
            else:self.stop_trace_omitted+=1

        def queue_snapshot(self):
            channel=getattr(self.service,'_channel',None)
            queue=getattr(channel,'_queue',None);messages=getattr(self.service,'messages',None)
            return {'channel_code':getattr(channel,'code',None),'channel_closed':getattr(channel,'_closed',None),
                'channel_qsize':queue.qsize() if queue is not None else 0,
                'channel_actual_maxsize':queue.maxsize if queue is not None else None,
                'tap_qsize':messages.qsize() if messages is not None else 0,
                'tap_actual_maxsize':messages.maxsize if messages is not None else None,
                'tap_payload_pending':sum(item is not getattr(messages,'_SHUTDOWN_SENTINEL',None) for item in messages._queue) if messages is not None else 0,
                'handler_tasks_active':sum(not task.done() for task in getattr(channel,'_pending_tasks',())),
                'serial_handler_active':bool(getattr(channel,'_probe_dispatch_active',False))}

        def has_stop_tail_pending(self):
            messages=getattr(self.service,'messages',None)
            if messages is None:return False
            # Python 3.12 SDK uses a sentinel, which is not a source message.
            sentinel=getattr(messages,'_SHUTDOWN_SENTINEL',None)
            return any(item is not sentinel for item in messages._queue)

        def observe_source_error(self, exc, *, origin=None):
            if self.source_error is None:
                origin=origin or getattr(exc,'stage',None) or 'dtx_read_pump'
                self.source_error = {'code': 'source_overflow' if isinstance(exc, asyncio.QueueFull) else
                                     getattr(exc, 'code', 'source_close_error' if origin=='source_close' else 'source_reader_error'),
                                     'type': type(exc).__name__, 'reason': str(exc)[:512], 'stage': origin,
                                     'host_monotonic_ns':time.monotonic_ns(),
                                     'observed_perf_counter_ns':time.perf_counter_ns(),
                                     'closing':self.closing,'lifecycle_phase':getattr(self,'stop_phase','capturing'),
                                     'owned_queue_snapshot':self.queue_snapshot()}

        async def cancel_owned_channel(self, connection, channel_code):
            from pymobiledevice3.dtx import PInt32
            pending = connection._pending_replies
            if not isinstance(pending, _CancelReplyTracking):
                pending = _CancelReplyTracking(pending)
                connection._pending_replies = pending
            task = asyncio.current_task()
            pending.owners[task] = self
            try:
                await connection._control_svc.cancel_channel(PInt32(channel_code))
            finally:
                del pending.owners[task]
                if not pending.owners and connection._pending_replies is pending:
                    pending.original.clear()
                    pending.original.update(pending)
                    connection._pending_replies = pending.original
            observation = self._cancel_reply_observation
            if observation is None or not await asyncio.shield(observation):
                self.trace_stop('cancel_reply_unconfirmed', channel_code=channel_code)
                raise ProbeError('source_cancel_reply_unconfirmed',
                                 'Cancel RPC returned without an ordered matching control reply',
                                 stage='source_close')

        def pending_cancel_reply(self, connection, fragment):
            if (self._cancel_request is None or self._cancel_reply_fenced
                    or fragment.channel_code != 0 or fragment.conversation_index != 1):
                return None
            identifier, future = self._cancel_request
            if (fragment.identifier == identifier
                    and connection._pending_replies.get(identifier) is future and not future.done()):
                return future
            return None

        def install_read_gate(self):
            # Instance-only wrappers compose with the already-installed worker guards.
            # The synchronous SDK enqueue cannot wait. Wait before calling that path,
            # leaving its shape/byte/handler checks in place. Only this owned tap waits.
            connection = self.service._channel._connection
            self.connection = connection
            self._previous_process = connection.__dict__.get('_process_message')
            self._previous_normalize = connection.__dict__.get('_normalize_reader_exception')
            process = connection._process_message
            check_discarded_message = getattr(type(connection)._process_message, '_perfcollect_check_message', None)
            normalize = connection._normalize_reader_exception
            channel=self.service._channel
            self._owned_observer_originals={}
            for name in ('_shutdown','_probe_error_observer','on_data','on_notification'):
                self._owned_observer_originals[name]=channel.__dict__.get(name)
            channel._probe_error_observer=self.observe_source_error
            if hasattr(channel,'_shutdown'):
                shutdown=channel._shutdown
                def observed_shutdown(reason=''):
                    snapshot=self.queue_snapshot()
                    if not channel._closed and (snapshot['channel_qsize'] or snapshot['serial_handler_active'] or snapshot['handler_tasks_active']):
                        exc=ProbeError('source_shutdown_pending','Channel shutdown with unconfirmed queued/in-flight messages',stage='source_close')
                        self.observe_source_error(exc)
                    return shutdown(reason)
                channel._shutdown=observed_shutdown
            for name in ('on_data','on_notification'):
                callback=getattr(channel,name,None)
                if callback is None:continue
                def wrap(callback):
                    async def observed_callback(*args):
                        try:return await callback(*args)
                        except Exception as exc:self.observe_source_error(exc,origin='tap_handler');raise
                    return observed_callback
                setattr(channel,name,wrap(callback))
            async def gated(raw, fragment):
                code = -fragment.channel_code if fragment.conversation_index % 2 == 0 else fragment.channel_code
                channel = self.service._channel
                if code == channel.code:
                    if self._cancel_reply_fenced and fragment.conversation_index==0:
                        if check_discarded_message is not None:
                            check_discarded_message(connection, raw, fragment)
                        self.observe_source_error(ProbeError(
                            'source_post_cancel_message','Owned-channel message after cancel reply',stage='source_close'))
                        # The reply bounds this channel's prefix; keep draining
                        # admitted messages and leave other DTX sources live.
                        return
                    if channel._closed and fragment.conversation_index==0:
                        exc=ProbeError('source_post_cancel_message','Owned-channel message after local cancellation',stage='source_close')
                        self.observe_source_error(exc)
                        raise exc
                    gate_started=time.perf_counter_ns()
                    deadline = gate_started+int(gate_wait_s*1_000_000_000)
                    if channel._queue.full():self.source_waits += 1
                    while channel._queue.full() and not channel._closed:
                        if time.perf_counter_ns() >= deadline:
                            exc = ProbeError('source_backpressure_timeout', 'Tap channel stayed full at bounded read gate', stage='dtx_read_pump')
                            self.observe_source_error(exc)
                            detail={'wait_limit_s':gate_wait_s,'wait_elapsed_ns':time.perf_counter_ns()-gate_started,
                                'gate_started_host_perf_ns':gate_started}
                            if backpressure_snapshot is not None:
                                try:detail['pipeline']=backpressure_snapshot()
                                except Exception as diagnostic_error:detail['diagnostic_error']=type(diagnostic_error).__name__
                            self.source_error['backpressure_diagnostic']=detail
                            raise exc
                        await asyncio.sleep(.001)
                future = self.pending_cancel_reply(connection, fragment)
                observation = None
                if future is not None:
                    observation = asyncio.get_running_loop().create_future()
                    self._cancel_reply_observation = observation
                try:
                    result = await process(raw, fragment)
                    if future is not None and future.done() and not future.cancelled() and future.exception() is None:
                        reply = future.result()
                        if (reply.channel_code==0 and reply.conversation_index==1
                                and reply.identifier==fragment.identifier
                                and reply.type in (DTXMessageType.OK, DTXMessageType.OBJECT)):
                            # Finish the fence inside the serial reader. The
                            # RPC waiter may resume during the SDK's fair yield.
                            self._cancel_reply_fenced = True
                            self.trace_stop('cancel_reply_fenced', request_identifier=fragment.identifier,
                                            channel_code=channel.code)
                    return result
                except Exception as exc:
                    self.observe_source_error(exc)
                    raise
                finally:
                    if observation is not None:
                        observation.set_result(self._cancel_reply_fenced)
            def observed(exc):
                self.observe_source_error(exc)
                return normalize(exc)
            connection._process_message = gated
            connection._normalize_reader_exception = observed

        def restore_read_gate(self):
            if self.connection is not None:
                channel=self.service._channel
                for name,previous in self._owned_observer_originals.items():
                    if previous is None:channel.__dict__.pop(name,None)
                    else:setattr(channel,name,previous)
                for name, previous in (('_process_message', self._previous_process),
                                       ('_normalize_reader_exception', self._previous_normalize)):
                    if previous is None:self.connection.__dict__.pop(name, None)
                    else:setattr(self.connection, name, previous)
                self.connection = None

        def cleanup_observers(self):
            # Keep observing through decode drain and owned resource teardown.
            channel=getattr(self.service,'_channel',None)
            if self.connection is not None and channel is not None and not channel._closed:
                self.observe_source_error(ProbeError('source_close_incomplete','Owned channel remained open at observer release',stage='source_close'))
                channel._connection._services.pop(channel.code,None);channel._connection._channels.pop(channel.code,None)
                channel._shutdown('forced local release after incomplete Activity close')
                self.stop_integrity={**self.stop_integrity,'status':'failed','forced_local_release':True}
            self.trace_stop('observers_released')
            self.restore_read_gate()

        async def prepare(self):
            if self.prepare_error is not None:raise self.prepare_error
            if self.service is not None:return
            if self.prepare_attempted:
                raise self.prepare_error or ProbeError('prepare_failed','Owned channel acquisition already attempted',stage='start')
            self.prepare_attempted=True
            from pymobiledevice3.dtx.channel import DTXChannel
            try:
                with _serial_channel_dispatch(DTXChannel, limits.receive_queue):
                    self.service = await self.tap._service_ref()
            except BaseException as exc:
                self.prepare_error=exc
                raise
            try:
                if self.service.messages.qsize():
                    raise ProbeError('protocol_error', 'Unexpected pre-start queued data', stage='start')
                self.service.messages = RawQueue()
                if self.service._channel._queue.maxsize!=limits.receive_queue:
                    raise ProbeError('protocol_error','Owned Activity channel actual queue capacity differs from declared bound',stage='start')
            except BaseException as exc:
                self.prepare_error=exc
                raise
        async def start(self):
            await self.prepare()
            self.install_read_gate()
            await self.service.set_config_(self.tap._config)
            await self.service.start()

        async def read(self):
            return await self.service.messages.get()

        async def close(self):
            if self.closed:return
            self.closed = True;self.closing = True
            self.trace_stop('stop_begin',queues=self.queue_snapshot())
            stop_reply_required=getattr(self,'require_stop_reply',False)
            stop_reply_observed=False
            from pymobiledevice3.services.dvt.instruments.tap import TapChannel
            channel=getattr(self.service,'_channel',None)
            real_owned=isinstance(self.tap._channel,TapChannel) and channel is not None
            try:
                try:
                    if self.service is not None:
                        if stop_reply_required:
                            self.trace_stop('source_stop_request_begin',channel_code=self.service._channel.code)
                            await self.service._channel.invoke('stop',expects_reply=True)
                            stop_reply_observed=True
                            self.trace_stop('source_stop_reply_observed',channel_code=self.service._channel.code,
                                            queues=self.queue_snapshot())
                        else:
                            await self.service.stop()
                            self.trace_stop('stop_local_returned_no_ACK')
                    if real_owned:
                        connection=channel._connection
                        self.trace_stop('cancel_request_begin')
                        # SDK cancel_channel shuts the local reader before ACK.
                        # Ask the same SDK control RPC first, while receive and
                        # the real two-slot dispatch/service consumers stay live.
                        await self.cancel_owned_channel(connection, channel.code)
                        self.trace_stop('cancel_reply_returned')
                        while True:
                            await asyncio.sleep(.001)
                            async with connection._channel_lock:
                                q=self.queue_snapshot()
                                if q['channel_qsize'] or q['serial_handler_active'] or q['handler_tasks_active'] or self.has_stop_tail_pending():continue
                                connection._services.pop(channel.code,None)
                                connection._channels.pop(channel.code,None)
                                channel._shutdown('owned Activity cancel reply, local queues drained')
                                break
                            # The outer close_s deadline bounds this wait.
                        self.trace_stop('owned_channel_closed',queues=self.queue_snapshot())
                finally:
                    if self.tap._channel is not None:await self.tap._channel.close()
                if self.source_error is not None:
                    raise ProbeError('source_close_integrity','Observed source error, including stop/close phase',stage='source_close')
                self.stop_integrity={'status':'local_cancel_reply_and_queues_drained' if real_owned else ('source_not_opened' if self.service is None else 'fixture_or_no_source_close'),
                    'cancel_reply_observed':real_owned,'source_stop_reply_required':stop_reply_required,
                    'source_stop_reply_observed':stop_reply_observed,
                    'remote_resource_cleanup':'unknown','queues':self.queue_snapshot()}
            except BaseException as exc:
                if not isinstance(exc,asyncio.CancelledError):self.observe_source_error(exc,origin='source_close')
                self.trace_stop('close_failed',error_type=type(exc).__name__,queues=self.queue_snapshot())
                self.stop_integrity={'status':'failed','cancel_reply_observed':any(x['phase']=='cancel_reply_returned' for x in self.stop_trace),
                    'source_stop_reply_required':stop_reply_required,'source_stop_reply_observed':stop_reply_observed,
                    'remote_resource_cleanup':'unknown','queues':self.queue_snapshot(),'error_type':type(exc).__name__}
                if real_owned and not channel._closed:
                    channel._connection._services.pop(channel.code,None);channel._connection._channels.pop(channel.code,None)
                    channel._shutdown('owned Activity close failed; prefix integrity unverified')
                raise

        async def stop_receiving(self):
            # Stop the owned source at the capture deadline, before draining disk
            # and event work. Derivation time must not prolong device acquisition.
            await self.close()

    return Session()


@contextmanager
def _serial_channel_dispatch(channel_class, queue_size):
    original_init = channel_class.__init__
    original_reader = channel_class._reader_loop

    def bounded_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        if self._queue.qsize():
            raise ProbeError('protocol_error', 'New DTX channel unexpectedly contains data', stage='start')
        self._queue = asyncio.Queue(maxsize=queue_size)

    async def serial_reader(self):
        while not self._closed:
            try:
                message = await self._queue.get()
                self._probe_dispatch_active=True
                try:await self._handle_message(message)
                finally:self._probe_dispatch_active=False
            except asyncio.CancelledError:
                break
            except Exception as exc:
                observer=getattr(self,'_probe_error_observer',None)
                if observer is not None:observer(exc)
                if not self._closed:
                    raise
                break
        self._shutdown('serial activity probe reader exiting')

    channel_class.__init__ = bounded_init
    channel_class._reader_loop = serial_reader
    try:
        yield
    finally:
        channel_class.__init__ = original_init
        channel_class._reader_loop = original_reader


async def _await_bounded(awaitable, timeout, stage):
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait((task,), timeout=timeout)
    if task in done:
        return task.result()
    task.cancel()
    done, _ = await asyncio.wait((task,), timeout=.05)
    if not task.done():
        task.add_done_callback(lambda item: None if item.cancelled() else item.exception())
        raise ProbeError('unsettled_async_call', 'Cancellation-resistant SDK call; parent deadline required', stage=stage)
    if not task.cancelled():
        task.exception()
    raise ProbeError('timeout', 'Bounded stage expired', stage=stage)


async def _open_real_provider(config):
    verify_sdk_contract()
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    transport = config['transport']
    resources = []
    try:
        if transport['kind'] == 'usb':
            from pymobiledevice3.lockdown import create_using_usbmux
            connection = await create_using_usbmux(serial=transport['serial'], autopair=False, connection_type='USB')
        else:
            from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
            connection = RemoteServiceDiscoveryService((transport['host'], transport['port']))
            await connection.connect()
        resources.append(connection)
        provider = DvtProvider(connection)
        resources.append(provider)
        await provider.connect()
        return provider, resources
    except BaseException:
        for resource in reversed(resources):
            try:
                await resource.close()
            except Exception:
                pass
        raise


def _base_manifest(config, limits, contract):
    return {
        **describe(),
        'mode': 'capture',
        'sdk_imported': not config.get('synthetic', False),
        'device_commands': not config.get('synthetic', False),
        'network_calls': config['transport']['kind'] == 'rsd' and not config.get('synthetic', False),
        'status': 'running',
        'started_at': _host_time(),
        'target': {'app_id': config['app_id'], 'pid': config['pid'],
                   'process_instance': 'unknown', 'target_exit_observed': 'unknown', 'pid_reuse_observed': 'unknown'},
        'review': config['review'],
        'transport_kind': config['transport']['kind'],
        'limits': vars(limits),
        'sdk_contract': contract,
        'counts': {'messages': 0, 'data_payloads': 0, 'decoded_notifications': 0, 'rows': 0,
                   'target_pid_field_rows': 0, 'lexical_frame_candidates': 0, 'parse_errors': 0, 'emitted_rows': 0},
        'capture_status':'not_started', 'derivation_status':'not_started',
        'durability':{'schema':'activity-durability-v2','confirmed_source_messages':0,'confirmed_index_bytes':0,
                      'confirmed_DATA_bytes':0,'confirmed_event_bytes':0,'event_commit_batches':0},
        'raw_bytes': 0,
        'time_mappings': [],
        'loss_or_drop': 'unknown',
        'source_buffering': {'dtx_channel_queue': 2, 'tap_service_queue': 2,
                             'pending_stage_messages':limits.pending_messages,'pending_stage_bytes':limits.pending_bytes,
                             'derivation_storage':'bounded_durable_ledger_not_RAM_FIFO',
                             'source_gate_wait_s':limits.queue_wait_s,
                             'slow_consumer': 'bounded_pre_enqueue_wait_then_explicit_failure_not_lossless',
                             'fragment_reassembly_before_probe': 'SDK_MAX_BUFFERED_COUNT_100_MAX_BUFFERED_SIZE_30MiB'},
        'real_device_validation': 'synthetic_only' if config.get('synthetic') else 'not_asserted_by_capture_tool',
    }


class _Pending:
    """A single-producer FIFO with count + byte bounds, including in-flight work."""
    def __init__(self, limits):
        self.limits = limits
        self.queue = asyncio.Queue(maxsize=limits.pending_messages)
        self.bytes = self.count = self.peak_bytes = self.peak_count = 0

    async def put(self, item, size):
        deadline = time.monotonic() + self.limits.queue_wait_s
        while self.count >= self.limits.pending_messages or self.bytes + size > self.limits.pending_bytes:
            if time.monotonic() >= deadline:
                raise ProbeError('pending_budget_exceeded', 'Pending persistence/derivation FIFO exceeded bounded wait', stage='pipeline')
            await asyncio.sleep(.001)
        self.count += 1;self.bytes += size
        self.peak_count = max(self.peak_count,self.count);self.peak_bytes = max(self.peak_bytes,self.bytes)
        self.queue.put_nowait((item,size))

    def release(self, size):
        self.count -= 1;self.bytes -= size

    def summary(self):
        return {'peak_messages_including_inflight':self.peak_count,'peak_bytes_including_inflight':self.peak_bytes,
                'remaining_messages':self.count,'remaining_bytes':self.bytes,
                'message_limit':self.limits.pending_messages,'byte_limit':self.limits.pending_bytes}


async def _capture_pipeline(config, session, output, manifest, limits, emit, stop_event, started, io_jobs, native_consumer=None):
    from .activity_read_owner import ActivityReadOwner,WAITING
    read_owner=ActivityReadOwner(session.read)
    ingress = _Pending(limits)
    received_done = asyncio.Event();spooled_done = asyncio.Event();halt = asyncio.Event();new_record = asyncio.Event()
    errors = [];received_bytes = 0;received_count = 0;durable_count = 0;confirmed_index_bytes = 0
    derived_records = 0;derived_raw_end = 0;peak_backlog = 0;peak_backlog_bytes = 0
    confirmed_event_bytes = 0;confirmed_event_batches = 0
    capture_started = time.monotonic();peak_io_jobs = 0
    manifest['capture_status'] = 'receiving'
    manifest['derivation_status'] = 'running'
    manifest['durability'].update({'schema':'activity-durability-v2','primary':'DATA plus index fsync per source message',
        'derived':'first event immediate; subsequent bounded batch fsync before any emit',
        'event_batch_rows':limits.event_batch_rows,'event_batch_bytes':limits.event_batch_bytes,
        'event_batch_flush_trigger_s':limits.event_batch_s,'events_rebuildable_from_confirmed_ledger':True})
    manifest['counts']['emitted_rows'] = 0

    def backlog():
        nonlocal peak_backlog,peak_backlog_bytes
        peak_backlog = max(peak_backlog,durable_count-derived_records)
        peak_backlog_bytes = max(peak_backlog_bytes,manifest['raw_bytes']-derived_raw_end)

    def fail(exc, stage, *, stop_source=True):
        if not hasattr(exc,'_probe_observed_ns'):exc._probe_observed_ns = time.monotonic_ns()
        if not hasattr(exc,'_probe_observed_perf_ns'):exc._probe_observed_perf_ns = time.perf_counter_ns()
        errors.append((exc,stage))
        if stop_source:halt.set()

    async def work(function, *args):
        nonlocal peak_io_jobs
        def observed_work():
            try:return function(*args)
            except BaseException as exc:
                # Observe the failure in the worker, not when a delayed loop
                # eventually resumes its Future after another source error.
                if not hasattr(exc,'_probe_observed_ns'):exc._probe_observed_ns = time.monotonic_ns()
                if not hasattr(exc,'_probe_observed_perf_ns'):exc._probe_observed_perf_ns = time.perf_counter_ns()
                raise
        future = asyncio.get_running_loop().run_in_executor(None,observed_work)
        io_jobs.add(future);peak_io_jobs = max(peak_io_jobs,len(io_jobs))
        future.add_done_callback(io_jobs.discard)
        return await asyncio.shield(future)

    async def next_item():
        while not received_done.is_set() or not ingress.queue.empty():
            try:return await asyncio.wait_for(ingress.queue.get(),.02)
            except TimeoutError:pass
        return None

    async def accept(kind,payload):
        nonlocal received_count,received_bytes
        seq = received_count+1
        if seq > limits.messages:raise ProbeError('budget_exceeded','Message count exceeded',stage='receive')
        if kind=='data':
            if type(payload) is not bytes:raise ProbeError('protocol_error','DTX DATA payload is not bytes',stage='receive')
            size = len(payload)
            if size > limits.message_bytes or received_bytes+size > limits.total_bytes:
                raise ProbeError('budget_exceeded','Single/total raw byte budget exceeded',stage='receive')
        elif kind=='plist':
            size = len(_json(_native_value(payload,limits)))
            if size > limits.message_bytes:raise ProbeError('budget_exceeded','Decoded notice byte budget exceeded',stage='receive')
        else:raise ProbeError('protocol_error','Unknown tap message kind',stage='receive')
        await ingress.put((seq,kind,payload),size)
        received_count=seq
        if kind=='data':received_bytes+=size
        manifest['counts']['messages'] = seq

    async def stop_with_tail():
        cutoff=received_count
        manifest['source_cutoff']={'last_received_seq':cutoff,'host_monotonic_ns':time.monotonic_ns(),
            'host_perf_counter_ns':time.perf_counter_ns(),'capture_elapsed_s':time.monotonic()-capture_started,
            'meaning':'stop request boundary, not device generation or physical capture boundary'}
        manifest['stop_tail']={'received_messages':0,'received_DATA_bytes':0,'confirmed_messages':0,'confirmed_DATA_bytes':0,
            'same_source_byte_and_message_budgets':True,'generation_relative_to_cutoff':'unknown'}
        stop=asyncio.create_task(_await_bounded(session.stop_receiving(),limits.close_s,'source_stop'))
        try:
            if received_count!=manifest['counts']['messages']:
                raise ProbeError('stop_tail_unrecordable','Previously rejected source record; no noncontiguous tail appended',stage='source_stop')
            async with asyncio.timeout(limits.close_s):
                while read_owner.pending or not stop.done() or session.has_stop_tail_pending():
                    try:item=await read_owner.poll(.02,monitor_budget=False)
                    except Exception as exc:
                        if isinstance(exc,(EOFError,StopAsyncIteration)) or type(exc).__name__ in ('QueueShutDown','QueueShutDownError'):
                            await stop;break
                        raise
                    if item is WAITING:continue
                    kind,payload=item
                    try:await accept(kind,payload)
                    except Exception as exc:read_owner.reject_delivery(exc);raise
                    read_owner.commit()
                    manifest['stop_tail']['received_messages']+=1
                    if kind=='data':manifest['stop_tail']['received_DATA_bytes']+=len(payload)
                await stop
        except BaseException as exc:
            if not hasattr(exc,'_probe_observed_ns'):exc._probe_observed_ns=time.monotonic_ns()
            if not hasattr(exc,'_probe_observed_perf_ns'):exc._probe_observed_perf_ns=time.perf_counter_ns()
            raise
        finally:
            if not stop.done():stop.cancel()
            await asyncio.gather(stop,return_exceptions=True)

    async def receive():
        nonlocal received_bytes,received_count
        try:
            while not halt.is_set() and time.monotonic()-capture_started < limits.duration_s:
                if stop_event is not None and stop_event.is_set():break
                remaining = limits.duration_s-(time.monotonic()-capture_started)
                item=await read_owner.poll(min(.25,max(.001,remaining)))
                if item is WAITING:continue
                kind,payload=item
                try:await accept(kind,payload)
                except Exception as exc:read_owner.reject_delivery(exc);raise
                read_owner.commit()
            manifest['capture_status'] = 'failed' if halt.is_set() else 'completed'
            manifest['capture_stop_reason'] = 'raw_failure' if halt.is_set() else (
                'user_stop' if stop_event is not None and stop_event.is_set() else 'duration_limit')
        except asyncio.CancelledError as exc:
            manifest['capture_status']='cancelled'
            fail(exc,'receive_cancelled')
            raise
        except Exception as exc:
            manifest['capture_status'] = 'source_closed' if isinstance(exc,(EOFError,StopAsyncIteration)) else 'failed'
            fail(exc,'receive')
        finally:
            try:
                if hasattr(session,'stop_receiving'):
                    if getattr(session,'supports_stop_tail',False):await stop_with_tail()
                    else:await _await_bounded(session.stop_receiving(),limits.close_s,'source_stop')
                    manifest['source_stop'] = {'status':'local_call_returned','elapsed_s':time.monotonic()-started,
                                               'capture_elapsed_s':time.monotonic()-capture_started}
            except Exception as exc:
                manifest['capture_status'] = 'failed'
                manifest['source_stop'] = {'status':'failed','type':type(exc).__name__,'reason':str(exc)[:512]}
                fail(exc,'source_stop')
            finally:
                manifest['read_handoff']=await read_owner.close()
                received_done.set()

    async def spool():
        nonlocal durable_count,confirmed_index_bytes
        broken = False
        try:
            while True:
                entry = await next_item()
                if entry is None:break
                (seq,kind,payload),size = entry
                try:
                    if broken:continue
                    if kind=='data':
                        await work(output.write_raw,seq,payload)
                        manifest.setdefault('first_raw_durable_elapsed_s',time.monotonic()-started)
                        manifest['counts']['data_payloads'] += 1;manifest['raw_bytes'] += len(payload)
                    else:
                        values = _time_mapping_from_decoded(payload)
                        ref = await work(output.write_decoded_notice,seq,payload,values)
                        manifest['counts']['decoded_notifications'] += 1
                        if values is not None:
                            manifest['time_mappings'].append({'source':'decoded_plist_notice','decoded_ref':ref,
                                                              'identity':'decoded_only','values':values})
                    if 'source_cutoff' in manifest and seq>manifest['source_cutoff']['last_received_seq']:
                        manifest['stop_tail']['confirmed_messages']+=1
                        if kind=='data':manifest['stop_tail']['confirmed_DATA_bytes']+=len(payload)
                    durable_count += 1;confirmed_index_bytes = output.index_offset
                    manifest['last_raw_durable_elapsed_s'] = time.monotonic()-started
                    backlog();new_record.set()
                except Exception as exc:
                    fail(exc,'persist_raw');broken = True;manifest['capture_status'] = 'failed'
                finally:ingress.release(size)
        finally:spooled_done.set();new_record.set()

    async def derive():
        nonlocal derived_records,derived_raw_end,confirmed_event_bytes,confirmed_event_batches
        cursor = 0;mapping = None;batch = [];batch_bytes = 0;batch_started = 0;current = None
        async def commit():
            nonlocal batch,batch_bytes,batch_started,confirmed_event_bytes,confirmed_event_batches
            if not batch:return
            confirmed = batch
            # Detach before I/O: a failed/partially written batch is never retried
            # by the valid-prefix flush in the exception path.
            batch = [];batch_bytes = 0;batch_started = 0
            await work(output.write_events,confirmed)
            confirmed_event_bytes = output.event_offset;confirmed_event_batches += 1
            manifest.setdefault('first_event_durable_elapsed_s',time.monotonic()-started)
            manifest['last_event_durable_elapsed_s'] = time.monotonic()-started
            # Count the entire fsynced batch even if the caller fails midway
            # through callbacks; emitted_rows is deliberately a separate count.
            manifest['counts']['rows'] += len(confirmed)
            manifest['counts']['target_pid_field_rows'] += sum(e['target_pid_match'] is True for e in confirmed)
            manifest['counts']['lexical_frame_candidates'] += sum(e['lexical_frame_candidate'] for e in confirmed)
            for event in confirmed:
                emit(event);manifest['counts']['emitted_rows'] += 1
                if native_consumer is not None and event['role']=='record':
                    manifest.setdefault('first_native_record_ACK_elapsed_s',time.monotonic()-started)
        try:
            while True:
                if derived_records >= durable_count:
                    if spooled_done.is_set():break
                    new_record.clear()
                    try:await asyncio.wait_for(new_record.wait(),.02)
                    except TimeoutError:pass
                    continue
                next_cursor,current,payload = await work(output.read_record,cursor,confirmed_index_bytes)
                seq = current['seq']
                if native_consumer is not None:
                    events = await work(native_consumer.feed_confirmed,current,payload)
                    if native_consumer.raw_mapping_observed is not None:
                        manifest['time_mappings'].append({'source':'raw_bplist_notice','raw_ref':current['raw_ref'],'values':native_consumer.raw_mapping_observed})
                    for event in events:
                        size = len(_json(event))
                        if size>limits.event_batch_bytes:
                            error=ProbeError('event_size_budget','One native diagnostic event exceeds batch bytes',stage='persist_event')
                            error.evidence={'event_bytes':size,'event_limit':limits.event_batch_bytes}
                            raise error
                        if batch and batch_bytes+size>limits.event_batch_bytes:await commit()
                        if not batch:batch_started=time.monotonic()
                        batch.append(event);batch_bytes+=size
                        if manifest['counts']['rows']==0 or len(batch)>=limits.event_batch_rows or \
                                time.monotonic()-batch_started>=limits.event_batch_s:
                            await commit()
                    await commit()
                    native_consumer.check_error()
                elif current['kind']=='plist':
                    if current.get('time_mapping') is not None:
                        mapping = {'message_seq':seq,'payload_index_seq':seq,'identity':'decoded_only'}
                elif payload.startswith(b'bplist'):
                    if not config.get('synthetic'):
                        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
                        values = _time_mapping_from_raw(await work(_parse_time_mapping,payload))
                        if values is not None:
                            mapping = {'message_seq':seq,'raw_ref':current['raw_ref']}
                            manifest['time_mappings'].append({'source':'raw_bplist_notice','raw_ref':current['raw_ref'],'values':values})
                else:
                    try:rows = await work(session.parser.parse,payload)
                    except Exception:
                        manifest['counts']['parse_errors'] += 1
                        raise
                    for row,native in rows:
                        if manifest['counts']['rows']+len(batch) >= limits.rows:
                            raise ProbeError('budget_exceeded','Row record budget exceeded',stage='persist_event')
                        event = _summarize_row(row,native,seq,current['raw_ref'],mapping,config['pid'],limits)
                        size = len(_json(event))
                        if size > limits.event_batch_bytes:
                            raise ProbeError('budget_exceeded','One event exceeds batch bytes',stage='persist_event')
                        if batch and batch_bytes+size > limits.event_batch_bytes:await commit()
                        if not batch:batch_started = time.monotonic()
                        batch.append(event);batch_bytes += size
                        if manifest['counts']['rows']==0 or len(batch)>=limits.event_batch_rows or \
                                time.monotonic()-batch_started>=limits.event_batch_s:
                            await commit()
                    await commit()
                cursor = next_cursor;derived_records += 1
                if current['kind']=='data':derived_raw_end = current['raw_ref']['offset']+current['raw_ref']['length']
                manifest['last_fully_derived_message_seq'] = seq
                backlog()
            if native_consumer is not None:await work(native_consumer.finish)
            manifest['derivation_status'] = 'completed'
        except Exception as exc:
            if current is not None:
                evidence = dict(getattr(exc,'evidence',{}));evidence.update(message_seq=current['seq'],raw_ref=current.get('raw_ref'))
                exc.evidence = evidence
            fail(exc,'derive',stop_source=False)
            manifest['derivation_status'] = 'failed'
            # Preserve a valid pending prefix, never emit it before its batch fsync.
            try:await commit()
            except Exception as secondary:fail(secondary,'persist_event',stop_source=False)

    tasks=[asyncio.create_task(coro()) for coro in (receive,spool,derive)]
    try:
        await _await_bounded(asyncio.gather(*tasks),max(.001,limits.overall_s-(time.monotonic()-started)),'pipeline')
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        if manifest['derivation_status']=='running':manifest['derivation_status']='incomplete_deadline_or_cancelled'
        if manifest['capture_status']=='receiving':manifest['capture_status']='incomplete_deadline_or_cancelled'
        manifest['durability'].update(confirmed_source_messages=durable_count,confirmed_index_bytes=confirmed_index_bytes,
                                      confirmed_DATA_bytes=manifest['raw_bytes'],confirmed_event_bytes=confirmed_event_bytes,
                                      event_commit_batches=confirmed_event_batches)
        manifest['pipeline']={'raw_persistence':ingress.summary(),
            'event_derivation':{'storage':'confirmed_disk_ledger','volatile_payloads_max':1,'derived_messages':derived_records,
                'remaining_messages':durable_count-derived_records,'peak_durable_backlog_messages':peak_backlog,
                'peak_durable_backlog_DATA_bytes':peak_backlog_bytes,'ledger_message_limit':limits.messages,
                'ledger_DATA_byte_limit':limits.total_bytes,'ledger_index_byte_limit':limits.index_bytes},
            'peak_host_io_jobs':peak_io_jobs,'received_messages':received_count,'raw_and_events_separately_fsynced':True,
            'received_raw_bytes':received_bytes,'unconfirmed_received_messages':received_count-durable_count}
    errors.sort(key=lambda pair:getattr(pair[0],'_probe_observed_perf_ns',0))
    return errors


async def run_capture(config, *, emit, stop_event=None, session_factory=None, provider_resources=None,
                      owned_provider=None, source_started=None, owned_session=None):
    """One owned session; fake sessions are explicit synthetic fixtures, never device evidence."""
    validate_capture(config)
    if owned_provider is not None and (session_factory is not None or provider_resources is not None):
        raise ValueError('owned_provider cannot be combined with fixture factory or owned resources')
    if owned_session is not None and (owned_provider is None or getattr(owned_session,'_owned_provider',None) is not owned_provider):
        raise ValueError('Prepared source must belong to the same caller-owned provider')
    if not callable(emit):
        raise TypeError('emit callback required')
    limits = Limits(**config.get('limits', {}))
    backend=config.get('derivation_backend','python')
    if backend not in ('python','native-frames-v1'):raise ValueError('Unknown diagnostic derivation backend')
    native_consumer=None
    if backend=='native-frames-v1':
        from .native_activity_decoder import NativeDerivation
        try:native_consumer=NativeDerivation(config,limits) # Before any device open.
        except Exception as exc:
            error=ProbeError('native_preflight',str(exc)[:256],stage='preflight')
            error.evidence={'device_opened':False,'fallback':False}
            raise error from exc
    output_limits=replace(limits,event_bytes=native_consumer.contract['event_bytes']) if native_consumer is not None else limits
    try:output = _Output(config['output'], precreated=config.get('_output_precreated', False), limits=output_limits)
    except BaseException:
        if native_consumer is not None:native_consumer.close()
        raise
    contract = {'status': 'not_checked_for_fake_session'} if session_factory is not None else None
    manifest = _base_manifest(config, limits, contract)
    if native_consumer is not None:
        output.native_manifest_bytes=native_consumer.MANIFEST_BYTES
        manifest['derivation_backend']='native-frames-v1';manifest['native_preflight']=native_consumer.contract
        manifest['sdk_imported']=True
    try:output.manifest(manifest)
    except BaseException:
        if native_consumer is not None:native_consumer.close();output.close()
        raise
    resources = [] if provider_resources is None else list(provider_resources)
    provider = None if provider_resources is None else provider_resources[0]
    session = None
    primary_error = None
    io_jobs = set()
    seq = 0
    mapping_ref = None
    started = time.monotonic()
    stage = 'start'
    try:
        if session_factory is None:
            if owned_provider is None:
                provider, resources = await _await_bounded(_open_real_provider(config), limits.overall_s, 'connect')
            else:
                # The caller owns USB/RSD/DVT and its final wire/cleanup audit.
                contract = verify_sdk_contract()
                manifest['sdk_contract'] = contract
                provider = owned_provider
            session = owned_session or (_make_sdk_session(provider, limits) if native_consumer is None else _make_sdk_session(provider, limits,python_parser=False))
            if owned_session is not None and native_consumer is not None and session.parser is not None:
                raise ValueError('Native prepared source must disable the Python parser')
        else:
            if not config.get('synthetic'):
                raise ValueError('fake sessions require synthetic=True')
            session = session_factory(provider, limits)
        await _await_bounded(session.start(), limits.overall_s, 'start')
        manifest['source_started']={'host_monotonic_ns':time.monotonic_ns(),'host_perf_counter_ns':time.perf_counter_ns()}
        if source_started is not None:source_started.set()
        stage='pipeline'
        errors = await _capture_pipeline(config, session, output, manifest, limits, emit,
                                         stop_event, started, io_jobs,native_consumer)
        if errors:
            manifest['pipeline_errors'] = [{'type':type(exc).__name__,
                'code':getattr(exc,'code','source_eof' if isinstance(exc,(EOFError,StopAsyncIteration)) else 'probe_error'),
                'reason':str(exc)[:512],'stage':where,'evidence':getattr(exc,'evidence',None),
                'host_monotonic_ns':getattr(exc,'_probe_observed_ns',None),
                'observed_perf_counter_ns':getattr(exc,'_probe_observed_perf_ns',None)} for exc,where in errors[:8]]
            stage = errors[0][1]
            raise errors[0][0]
        manifest['status'] = 'completed'
    except (EOFError, StopAsyncIteration) as exc:
        primary_error = ProbeError('source_eof', str(exc), stage=stage)
        primary_error._probe_observed_ns = getattr(exc,'_probe_observed_ns',None)
        primary_error._probe_observed_perf_ns = getattr(exc,'_probe_observed_perf_ns',None)
        manifest['status'] = 'source_closed'
    except Exception as exc:
        if type(exc).__name__ == 'QueueShutDown':
            primary_error = ProbeError('source_eof', str(exc), stage=stage)
            primary_error._probe_observed_ns = getattr(exc,'_probe_observed_ns',None)
            primary_error._probe_observed_perf_ns = getattr(exc,'_probe_observed_perf_ns',None)
            manifest['status'] = 'source_closed'
        else:
            primary_error = exc
            manifest['status'] = 'failed'
            if stage == 'parse':
                manifest['counts']['parse_errors'] += 1
    except BaseException as exc:
        primary_error = exc
        manifest['status'] = 'failed'
        if stage == 'parse':
            manifest['counts']['parse_errors'] += 1
    primary_stage = stage
    if primary_error is not None:
        if not hasattr(primary_error,'_probe_observed_ns'):primary_error._probe_observed_ns=time.monotonic_ns()
        if not hasattr(primary_error,'_probe_observed_perf_ns'):primary_error._probe_observed_perf_ns=time.perf_counter_ns()
    io_settled = True
    if io_jobs:
        try:
            await _await_bounded(asyncio.shield(asyncio.gather(*list(io_jobs),return_exceptions=True)),limits.close_s,'io_settle')
        except BaseException:
            io_settled = False
            manifest['status'] = 'failed'
    close_errors = []
    if manifest.get('source_stop',{}).get('status')=='failed':
        close_errors.append(manifest['source_stop'])
    stage = 'close'
    for resource in ([session] if session is not None else []) + list(reversed(resources)):
        try:
            await _await_bounded(resource.close(), limits.close_s, 'close')
        except BaseException as exc:
            close_errors.append({'type': type(exc).__name__, 'reason': str(exc)[:512]})
    manifest['close'] = {'status': 'failed' if close_errors else 'closed', 'errors': close_errors}
    if hasattr(session,'cleanup_observers'):
        session.cleanup_observers()
        manifest['source_termination']={'integrity':session.stop_integrity,'events':session.stop_trace,
            'events_omitted':session.stop_trace_omitted,'scope':'owned Activity channel and observed connection through local cleanup; outer provider teardown separate'}
        if session.source_error is not None:
            manifest['source_termination']['integrity']={**session.stop_integrity,'status':'failed'}
            manifest['close']['status']='failed'
    if close_errors:
        manifest['status'] = 'failed'
    if primary_error is not None:
        manifest['error'] = {'code': getattr(primary_error, 'code', 'probe_error'),
                             'type': type(primary_error).__name__, 'stage': getattr(primary_error, 'stage', None) or primary_stage,
                             'reason': str(primary_error)[:1024],'evidence':getattr(primary_error,'evidence',None),
                             'host_monotonic_ns':getattr(primary_error,'_probe_observed_ns',None),
                             'observed_perf_counter_ns':getattr(primary_error,'_probe_observed_perf_ns',None)}
    source_error = getattr(session,'source_error',None)
    if source_error is not None:
        manifest['source_error'] = source_error
        previous = manifest.get('error',{})
        source_time = source_error.get('host_monotonic_ns',0)
        previous_time = previous.get('host_monotonic_ns') or time.monotonic_ns()
        if source_error.get('observed_perf_counter_ns') is not None and previous.get('observed_perf_counter_ns') is not None:
            source_first = source_error['observed_perf_counter_ns'] < previous['observed_perf_counter_ns']
        else:
            # A coarse timestamp tie cannot justify replacing an already observed
            # independent failure. EOF is the explicit causal near-cause exception.
            source_first = source_time < previous_time or (source_time==previous_time and previous.get('code')=='source_eof')
        if 'error' not in manifest or source_first:
            if 'error' in manifest:
                manifest['primary_error_before_source_promotion'] = manifest['error']
                if manifest['error'].get('code')=='source_eof' or manifest['error'].get('stage')=='receive':
                    manifest['receive_error'] = manifest['error']
            manifest['error'] = source_error
        manifest['status'] = 'failed'
    manifest['source_read_gate_waits'] = getattr(session,'source_waits',0)
    manifest['io_settled'] = io_settled
    manifest['finished_at'] = _host_time()
    manifest['elapsed_s'] = time.monotonic() - started
    manifest['confirmed_prefix_preserved'] = True
    manifest['loss_or_drop'] = 'unknown'
    manifest['attribution_usable'] = False
    manifest['app_fps'] = 'not_proven'
    if io_settled:
        if native_consumer is not None:
            if manifest.get('derivation_status')!='completed':manifest['status']='failed'
            try:native_consumer.finalize(output,manifest)
            except Exception as exc:
                manifest['status']='failed'
                manifest['native_summary_error']={'code':getattr(exc,'code','summary_write_error'),'reason':str(exc)[:256]}
            finally:native_consumer.close()
        if native_consumer is not None:
            try:output.manifest(manifest)
            finally:output.close()
        else:
            output.manifest(manifest)
            output.close()
    else:
        # A Python thread cannot be force-cancelled. Do not race its file handles
        # or assert final durability; the owned parent process deadline is final.
        manifest['finalization'] = 'unsettled_io_requires_owned_parent_deadline'
    return manifest


def _worker_entry(config, result_queue):
    try:
        if config.get('synthetic'):
            raise ValueError('synthetic fixtures must use run_capture with an explicit fake session')
        manifest = asyncio.run(run_capture(config, emit=lambda event: None))
        result_queue.put({'manifest': manifest})
    except BaseException as exc:
        detail={'type': type(exc).__name__, 'reason': str(exc)[:1024]}
        if getattr(exc,'code',None)=='native_preflight':detail.update(code=exc.code,stage=exc.stage,evidence=exc.evidence)
        result_queue.put({'error': detail})


def _capture_failure_receipt(config, code, reason, *, worker_launched):
    no_side_effects = not worker_launched or config.get('synthetic') is True
    observed = False if no_side_effects else 'unknown'
    return {
        'schema': SCHEMA,
        'mode': 'capture',
        'status': 'failed',
        'sdk_imported': observed,
        'device_commands': observed,
        'network_calls': observed,
        'request_scope': 'all_device_processes_sdk_has_no_reviewed_target_pid_filter',
        'transport_kind': config['transport']['kind'],
        'target': {'app_id': config['app_id'], 'pid': config['pid'], 'process_instance': 'unknown'},
        'error': {'code': code, 'stage': 'parent', 'reason': reason},
        'confirmed_prefix_preserved': 'inspect_fsynced_files' if worker_launched else 'no_worker_output',
        'loss_or_drop': 'unknown',
        'attribution_usable': False,
        'app_fps': 'not_proven',
        'output_report': {'status': 'not_written', 'reason': 'no_parent_timeout_report_for_this_branch'},
    }


def _write_exclusive_parent_report(output, receipt):
    path = output / 'manifest.parent-timeout.json'
    receipt['output_report'] = {'status': 'written_exclusive', 'path': path.name}
    try:
        with path.open('xb') as stream:
            stream.write(_json(receipt))
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        receipt['output_report'] = {'status': 'not_written', 'path': path.name,
                                    'reason': type(exc).__name__ + ': ' + str(exc)[:512]}
    return receipt


def run_with_parent_deadline(config):
    """The parent exclusively creates output before one worker may use it."""
    validate_capture(config)
    output = Path(config['output'])
    try:
        output.mkdir(exist_ok=False)
    except OSError as exc:
        return _capture_failure_receipt(config, 'output_create_failed', str(exc)[:1024], worker_launched=False)
    worker_config = dict(config)
    worker_config['_output_precreated'] = True
    try:
        context = multiprocessing.get_context('spawn')
        result_queue = context.Queue(maxsize=1)
        process = context.Process(target=_worker_entry, args=(worker_config, result_queue), name='activity-frame-probe')
    except BaseException as exc:
        return _capture_failure_receipt(config, 'worker_setup_failed', str(exc)[:1024], worker_launched=False)
    try:
        process.start()
    except BaseException as exc:
        result_queue.close()
        return _capture_failure_receipt(config, 'worker_start_failed', str(exc)[:1024], worker_launched=True)
    deadline = time.monotonic() + PARENT_DEADLINE_S
    result = None
    try:
        while time.monotonic() < deadline:
            try:
                result = result_queue.get(timeout=.1)
                break
            except queue.Empty:
                if not process.is_alive():
                    break
        if result is None and process.is_alive():
            process.terminate()
            process.join(2)
            failure = _capture_failure_receipt(
                config, 'parent_deadline', 'Worker exceeded independent 45 second parent deadline', worker_launched=True)
            return _write_exclusive_parent_report(output, failure)
    finally:
        process.join(2)
        result_queue.close()
    if result is None:
        return _capture_failure_receipt(config, 'worker_exit_without_result', 'Worker exited without a result',
                                        worker_launched=True)
    if 'error' in result:
        failure = _capture_failure_receipt(config, 'worker_error', result['error'].get('reason', 'Worker failed'),
                                           worker_launched=True)
        failure['error']['worker_detail'] = result['error']
        if result['error'].get('code')=='native_preflight':
            failure['error']['code']='native_preflight';failure['error']['stage']='preflight'
            failure.update(device_commands=False,network_calls=False,confirmed_prefix_preserved='no_worker_output',native_preflight='failed')
        return failure
    return result['manifest']
