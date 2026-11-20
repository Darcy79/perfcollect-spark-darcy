"""Bounded raw CoreProfile evidence. No SDK import or frame interpretation at import time."""
import asyncio
import base64
from dataclasses import dataclass
import datetime
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import time

from .transport import TransportError

SDK_VERSION = '11.32.0'
SOURCE_VERSION = 'perfcollectios-frame-raw-v1/pymobiledevice3-11.32.0'
SCHEMA = 'perfcollectios-frame-trace-probe-v1'
SDK_FILES = {
    'services/dvt/instruments/core_profile_session_tap.py': (42218, 'd45ea869460c6e092610501b1a2495c5726d9c75ae8ded385cfa03363136262f'),
    'services/dvt/instruments/device_info.py': (8151, 'dea5aad46e5b190d15411279349736daa68c24e9a02dadb2696f588fcf21eef9'),
    'services/dvt/instruments/process_control.py': (9180, 'bb38090535cc9864e1746d72a10bcc21d0e17ff1cb3e03510a21819b50d2ff08'),
    'dtx/service.py': (27251, '291e2b63327a6e23d863b4edea9f745c9c7fa5d4f70f93fe284d708e80e35192')}
SDK_FILES['dtx/channel.py']=(15719,'04d6ace2637e4fd8e6a3985fbf23a9ef60bbbab85872d7da564d21f8a55ffbc1')


def verify_sdk_contract():
    """Opt-in static filesystem check; does not import the SDK or connect to anything."""
    import importlib.metadata
    dist = importlib.metadata.distribution('pymobiledevice3')
    if dist.version != SDK_VERSION:
        raise TransportError('unsupported_version', 'Pinned CoreProfile SDK version differs')
    result = []
    for relative, (size, expected) in SDK_FILES.items():
        path = dist.locate_file('pymobiledevice3/' + relative)
        with path.open('rb') as stream:
            raw = stream.read(size+1)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != expected:
            raise TransportError('unsupported_version', 'CoreProfile SDK source contract differs', evidence={'module': relative})
        result.append({'module': relative, 'bytes': size, 'sha256': expected, 'status': 'matched'})
    return {'sdk_version': SDK_VERSION, 'sdk_imported': False, 'device_commands': False, 'source_checks': result}


@dataclass(frozen=True)
class Limits:
    duration_s: float = 10
    block_bytes: int = 8 * 1024**2
    total_bytes: int = 64 * 1024**2
    mapping_bytes: int = 4 * 1024**2  # each mapping artifact, not an unbounded dump
    records: int = 512
    nodes: int = 100000
    code_entries: int = 32768
    snapshots: int = 64
    stage_s: float = 4
    read_s: float = 4
    ack_s: float = 1
    close_s: float = 2
    overall_s: float = 40  # parent process hard deadline 45s

    def __post_init__(self):
        for name, upper in [('duration_s', 30), ('stage_s', 10), ('read_s', 10),
                            ('ack_s', 5), ('close_s', 5), ('overall_s', 40)]:
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
                raise ValueError(name + ' outside finite bounds')
        if self.duration_s < 1:
            raise ValueError('duration_s must be 1..30')
        for name, lower, upper in [('block_bytes', 1, 8*1024**2), ('total_bytes', 1, 64*1024**2),
                                   ('mapping_bytes', 256, 4*1024**2), ('records', 1, 4096),
                                   ('nodes', 32, 100000), ('code_entries', 1, 32768), ('snapshots', 2, 64)]:
            value = getattr(self, name)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(name + ' outside integer bounds')


def describe():
    return {'schema': SCHEMA, 'device_commands': False, 'sdk_imported': False,
            'modes': ['describe', 'mapping_only', 'capture'], 'default_mode': 'describe',
            'sample_callstacks': False, 'automatic_filter_expansion': False,
            'limits': vars(Limits()), 'hard_process_deadline_s': 45,
            'app_fps': 'not_implemented', 'real_device_validation': 'not_tested'}


def validate_filters(filters):
    """Explicit class/subclass filters only; a reason is required for every value."""
    if type(filters) is not list or not 1 <= len(filters) <= 16:
        raise ValueError('capture needs 1..16 reviewed filters')
    seen = set()
    result = []
    for row in filters:
        if type(row) is not dict or set(row) != {'class', 'subclass', 'reason'}:
            raise ValueError('filter must contain class, subclass, reason')
        cls, sub, reason = row['class'], row['subclass'], row['reason']
        if type(cls) is not int or not 0 < cls < 255 or type(sub) is not int or not 0 <= sub < 255:
            raise ValueError('class must be1..254, subclass0..254; wildcard classes forbidden')
        if type(reason) is not str or not reason.strip() or len(reason) > 1024:
            raise ValueError('each filter needs a bounded review reason')
        value = (cls << 24) | (sub << 16)
        if value in seen:
            raise ValueError('duplicate filter')
        seen.add(value)
        result.append({**row, 'value': value, 'value_hex': f'0x{value:08x}'})
    return result


def tagged(value, *, max_nodes=100000):
    """Exact integers and explicit tagged native objects; never str(unknown_object)."""
    count = 0

    def encode(item, depth=0):
        nonlocal count
        count += 1
        if count > max_nodes or depth > 24:
            raise TransportError('budget_exceeded', 'Mapping node/depth budget exceeded')
        if item is None or type(item) in (str, bool, int):
            return item
        if type(item) is float:
            return item if math.isfinite(item) else {'$type': 'nonfinite_float', 'value': repr(item)}
        if type(item) in (bytes, bytearray):
            return {'$type': 'bytes', 'base64': base64.b64encode(item).decode('ascii')}
        if isinstance(item, datetime.datetime):
            return {'$type': 'datetime', 'isoformat': item.isoformat(),
                    'timezone_status': 'explicit' if item.utcoffset() is not None else 'unknown'}
        if isinstance(item, datetime.tzinfo):
            offset = item.utcoffset(None)
            return {'$type': 'timezone', 'offset_seconds': None if offset is None else int(offset.total_seconds())}
        if isinstance(item, dict):
            if len(item) > max_nodes:
                raise TransportError('budget_exceeded', 'Mapping length budget exceeded')
            if all(type(k) is str for k in item):
                return {k: encode(v, depth+1) for k, v in item.items()}
            return {'$type': 'dict', 'items': [[encode(k, depth+1), encode(v, depth+1)] for k, v in item.items()]}
        if isinstance(item, (list, tuple)):
            if len(item) > max_nodes:
                raise TransportError('budget_exceeded', 'Sequence length budget exceeded')
            values = [encode(v, depth+1) for v in item]
            return values if isinstance(item, list) else {'$type': 'tuple', 'items': values}
        return {'$type': 'unsupported', 'python_type': type(item).__module__ + '.' + type(item).__qualname__}

    return encode(value)


def encode_json(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def error_record(exc, stage):
    code = getattr(exc, 'code', None)
    if code is None:
        code = ('source_eof' if isinstance(exc, (EOFError, StopAsyncIteration))
                or type(exc).__name__ in {'QueueShutDown', 'ConnectionTerminatedError'}
                else 'permission_denied' if isinstance(exc, PermissionError) else 'sdk_error')
    return {'code': code, 'stage': stage, 'error_type': type(exc).__name__,
            'reason': str(exc)[:1024], 'evidence': tagged(getattr(exc, 'evidence', None), max_nodes=4096)}


class _StopRequested(Exception):
    pass


async def bounded(awaitable, timeout, *, stage, unsettled, stop_event=None):
    """No unbounded gather: process owner must reap cancellation-resistant calls."""
    task = asyncio.ensure_future(awaitable)
    watcher = None
    if stop_event is not None:
        async def watch():
            while not stop_event.is_set():
                await asyncio.sleep(.01)
        watcher = asyncio.create_task(watch())
    tasks = (task, watcher) if watcher is not None else (task,)
    try:
        done, _ = await asyncio.wait(tasks, timeout=max(0, timeout), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result()  # Preserve a completed primary failure/ACK even if stop also arrived.
        if watcher is not None and watcher in done:
            raise _StopRequested()
        raise TransportError('timeout', 'Bounded frame stage expired', evidence={'stage': stage})
    finally:
        for pending in tasks:
            if not pending.done(): pending.cancel()
        await asyncio.wait(tasks, timeout=.05)
        for pending in tasks:
            if not pending.done():
                unsettled.append(stage)
                pending.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            elif not pending.cancelled():
                pending.exception()


def parse_codes(native, limits):
    if type(native) is not str:
        return {'schema': 'frame-trace-codes-v1', 'entries': [], 'native_text': tagged(native),
                'availability': 'unknown', 'missing': True, 'duplicates': [], 'parse_errors': []}
    if len(native.encode('utf-8')) > limits.mapping_bytes:
        raise TransportError('budget_exceeded', 'Trace code text exceeds mapping budget')
    entries, duplicates, errors, seen = [], [], [], set()
    for index, line in enumerate(native.splitlines()):
        if index >= limits.code_entries:
            raise TransportError('budget_exceeded', 'Trace code line count exceeded')
        if not line.strip():
            continue
        fields = line.split()
        try:
            if len(fields) != 2:
                raise ValueError('expected hex identifier and name')
            code = int(fields[0], 16)
            if not 0 <= code < 2**32:
                raise ValueError('identifier outside uint32')
        except ValueError:
            errors.append({'line_index': index, 'reason': 'invalid_identifier_or_shape'})
            continue
        if code in seen:
            duplicates.append({'entry_index': len(entries), 'debugid_hex': f'0x{code:08x}'})
        seen.add(code)
        entries.append({'debugid_hex': f'0x{code:08x}', 'native_identifier': fields[0], 'name': fields[1]})
    return {'schema': 'frame-trace-codes-v1', 'entries': entries, 'native_text': native,
            'availability': 'available' if entries else 'unknown', 'missing': not bool(native),
            'duplicates': duplicates, 'parse_errors': errors,
            'identifier_semantics': 'Original debugid retained; function low2 bits not stripped here'}


def host_peak_memory():
    try:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
                    'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                    'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            get_current = ctypes.windll.kernel32.GetCurrentProcess
            get_current.restype = wintypes.HANDLE
            get_info = ctypes.windll.psapi.GetProcessMemoryInfo
            get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            if not get_info(get_current(), ctypes.byref(counters), counters.cb):
                raise OSError('GetProcessMemoryInfo failed')
            return {'bytes': counters.PeakWorkingSetSize, 'method': 'GetProcessMemoryInfo.PeakWorkingSetSize',
                    'scope': 'current host process lifetime high-water, not capture-only; not phone memory'}
        import resource
        import sys
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return {'bytes': int(value if sys.platform == 'darwin' else value*1024), 'method': 'getrusage.ru_maxrss',
                'scope': 'current host process lifetime high-water; not phone memory'}
    except (OSError, ImportError, AttributeError):
        return {'bytes': None, 'reason': 'Host peak-memory measurement unavailable'}


class FrameTraceSource:
    """One borrowed DVT; owns created metadata channels and tap, never the provider.

    metadata_factory(dvt) -> open/codes/time_config/snapshot/close async interface.
    tap_factory(dvt, native_time_config, filters=set(...), sample_callstacks=False)
      -> start/read/close async interface. read raises EOFError on closure; b'' is a real block.
    emit(chunk_ref) must ACK durable=True. Each chunk is already fsynced before emit.
    """
    def __init__(self, dvt, output, *, app_id, pid, mode='mapping_only', filters=None,
                 review=None, execution='device_capture', limits=None, metadata_factory=None,
                 tap_factory=None, markers=None):
        if mode not in ('mapping_only', 'capture'):
            raise ValueError('source mode must be mapping_only or capture')
        if type(app_id) is not str or not app_id.strip() or len(app_id) > 1024:
            raise ValueError('explicit app_id required')
        if type(pid) is not int or not 0 < pid < 2**31:
            raise ValueError('explicit positive PID required')
        if execution not in ('synthetic', 'device_capture'):
            raise ValueError('invalid execution')
        self.filters = validate_filters(filters) if mode == 'capture' else []
        if mode == 'capture' and (type(review) is not str or not review.strip() or len(review) > 2048):
            raise ValueError('capture requires explicit filter review reference')
        self.dvt, self.output, self.app_id, self.pid = dvt, Path(output), app_id, pid
        self.mode, self.execution, self.review = mode, execution, review
        self.limits = limits or Limits()
        self.metadata_factory = metadata_factory or SDKMetadata
        self.tap_factory = tap_factory or SDKRawTap
        if markers is not None:
            if type(markers) is not dict or markers.get('source') != 'manual' \
                    or type(markers.get('markers')) is not list or len(markers['markers']) > 64:
                raise ValueError('Scene markers require source=manual and at most64 entries')
            for row in markers['markers']:
                if type(row) is not dict or type(row.get('host_monotonic_ns')) is not int \
                        or row['host_monotonic_ns'] < 0 or type(row.get('label')) is not str or len(row['label']) > 1024:
                    raise ValueError('Manual scene markers require integer host time and bounded label')
            if len(encode_json(tagged(markers,max_nodes=4096))) > 65536:
                raise ValueError('Scene marker input exceeds64KiB')
            markers = {**markers, 'clock_domain': 'host.monotonic', 'device_time_alignment': 'unknown'}
        self.markers = markers
        self.manifest = None
        self._used = False
        self._unsettled = []
        self._first_error = None
        self._stage = 'initialize'
        self._snapshots = []
        self._instance = None
        self._trusted = False

    def _write_mapping(self, name, value):
        data = encode_json(tagged(value, max_nodes=100000 if name == 'manifest.json' else self.limits.nodes))
        if len(data) > (512*1024 if name == 'manifest.json' else self.limits.mapping_bytes):
            raise TransportError('budget_exceeded', 'Mapping artifact byte quota exceeded', evidence={'file': name})
        path = self.output / name
        temporary = path.with_suffix(path.suffix + '.pending')
        with temporary.open('wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)

    async def _call(self, action, stage, timeout=None, *, honor_stop=True):
        self._stage = stage
        remaining = self._overall_deadline - time.monotonic()
        return await bounded(action, min(timeout or self.limits.stage_s, max(0, remaining)),
                             stage=stage, unsettled=self._unsettled,
                             stop_event=self._stop_event if honor_stop else None)

    async def _snapshot(self, metadata, phase):
        if len(self._snapshots) >= self.limits.snapshots:
            raise TransportError('budget_exceeded', 'Process snapshot count exhausted')
        snapshot = await self._call(metadata.snapshot(), 'process_map', honor_stop=phase != 'final')
        # Provider returns only explicitly requested identities, not a full private process dump.
        if type(snapshot) is not dict or type(snapshot.get('processes')) is not list:
            raise TransportError('protocol_error', 'Malformed process snapshot')
        snapshot = {**snapshot, 'host_monotonic_ns': time.monotonic_ns(), 'phase': phase}
        self._snapshots.append(snapshot)
        self._write_mapping('process-map.json', {
            'schema': 'frame-trace-process-map-v1', 'snapshots': self._snapshots,
            'covers_entire_capture_window': False, 'coverage_reason': 'Discrete identity polls; gaps and PID/TID reuse between polls unknown',
            'unknown_threads': True, 'pid_reuse_between_snapshots': 'unknown'})
        matches = [p for p in snapshot['processes'] if p.get('pid') == self.pid and p.get('app_id') == self.app_id]
        if len(matches) != 1 or snapshot.get('bundle_pid', self.pid) != self.pid:
            self._trusted = False
            raise TransportError('target_disappeared', 'Target PID/app mapping missing or changed')
        current = matches[0].get('process_instance')
        if phase == 'initial':
            self._instance = current
            self._trusted = current is not None
        elif self._instance is not None and current != self._instance:
            self._trusted = False
            raise TransportError('target_instance_changed', 'Native process instance changed or became unknown')
        return snapshot

    async def run(self, emit, stop_event):
        if self._used:
            raise RuntimeError('FrameTraceSource is single use')
        self._used = True
        if not callable(emit) or not callable(getattr(stop_event, 'is_set', None)):
            raise TypeError('emit and stop_event.is_set required')
        # Never create/reuse existing output, including failed captures.
        self.output.mkdir(exist_ok=False)
        started = time.monotonic_ns()
        cpu_started = time.process_time_ns()
        self._overall_deadline = time.monotonic() + self.limits.overall_s
        self._stop_event = stop_event
        manifest = {'schema': SCHEMA, 'execution': self.execution, 'source_version': SOURCE_VERSION,
                    'sdk_version': SDK_VERSION, 'mode': self.mode, 'target': {'app_id': self.app_id, 'pid': self.pid,
                    'process_instance': None, 'reason': 'not_observed'}, 'sample_callstacks': False,
                    'filters': self.filters, 'filter_review': self.review, 'status': 'in_progress',
                    'first_error': None, 'termination_reason': None, 'complete': False, 'truncated': False,
                    'event_loss': {'status': 'unknown', 'count': None, 'reason': 'Raw source does not interpret loss/sync records'},
                    'host_start_monotonic_ns': started, 'limits': vars(self.limits),
                    'typed_encoding': 'JSON integers exact; tagged bytes/base64, tuples, non-string dictionaries, datetime/timezone; unsupported objects explicitly tagged',
                    'attribution_usable': False, 'consumer_acknowledged_chunks': 0, 'chunks': 0, 'bytes': 0,
                    'cleanup': [], 'remote_cleanup': 'unknown'}
        self.manifest = manifest
        metadata, tap, pending = None, None, None
        external_cancel = None
        raw_hash = hashlib.sha256()
        try:
            for name in ('trace.bin', 'chunks.jsonl'):
                with (self.output/name).open('xb') as stream:
                    stream.flush()
                    os.fsync(stream.fileno())
            for name, schema in [('trace-codes.json', 'frame-trace-codes-v1'), ('time-config.json', 'frame-trace-time-config-v1'),
                                 ('process-map.json', 'frame-trace-process-map-v1')]:
                self._write_mapping(name, {'schema': schema, 'availability': 'not_observed',
                                          **({'entries': []} if name == 'trace-codes.json' else
                                             {'snapshots': []} if name == 'process-map.json' else {'native_config': None})})
            self._write_mapping('manifest.json', manifest)
            if self.markers is not None:
                self._write_mapping('scene-markers.json', self.markers)
            with (self.output/'trace.bin').open('ab') as binary, (self.output/'chunks.jsonl').open('ab') as chunks:
                if stop_event.is_set():
                    manifest.update(status='cancelled', termination_reason='stop_requested')
                else:
                    metadata = self.metadata_factory(self.dvt, app_id=self.app_id, pid=self.pid)
                    await self._call(metadata.open(), 'metadata_enter')
                    codes = parse_codes(await self._call(metadata.codes(), 'trace_codes'), self.limits)
                    self._write_mapping('trace-codes.json', codes)
                    native_time = await self._call(metadata.time_config(), 'time_config')
                    time_fields = {k: native_time.get(k) if isinstance(native_time, dict) else None
                                   for k in ('numer', 'denom', 'mach_absolute_time')}
                    self._write_mapping('time-config.json', {'schema': 'frame-trace-time-config-v1',
                        'native_config': tagged(native_time, max_nodes=self.limits.nodes), **time_fields,
                        'source': 'DeviceInfo.mach_time_info/native SDK fields; no hardcoded timebase',
                        'timestamp_unit': 'unknown_until_verified_native_timebase',
                        'host_arrivals_are_frame_times': False})
                    await self._snapshot(metadata, 'initial')
                    if self.mode == 'mapping_only':
                        manifest.update(status='complete', termination_reason='mapping_only')
                    elif stop_event.is_set():
                        manifest.update(status='cancelled', termination_reason='stop_requested')
                    else:
                        if not all(type(time_fields[k]) is int and time_fields[k] >= (1 if k != 'mach_absolute_time' else 0)
                                   for k in time_fields):
                            raise TransportError('source_semantics_unknown', 'Capture requires explicit integer native clock fields; mapping preserved')
                        tap = self.tap_factory(self.dvt, native_time,
                            filters={f['value'] for f in self.filters}, sample_callstacks=False)
                        await self._call(tap.start(), 'tap_enter')
                        from .frame_trace_runtime import capture_pipeline
                        await capture_pipeline(self,tap,metadata,emit,stop_event,manifest,binary,chunks)
                        await self._snapshot(metadata, 'final')
        except _StopRequested:
            manifest.update(status='cancelled', termination_reason='stop_requested')
        except asyncio.CancelledError as exc:
            external_cancel = exc
            manifest.update(status='cancelled', termination_reason='external_cancellation')
        except BaseException as exc:
            fault=getattr(tap,'fault',None)
            if fault is not None and fault.check() is not None:
                fault.observe(exc,self._stage)
                exc=fault.exception()
            primary_stage=(getattr(exc,'evidence',None) or {}).get('stage',self._stage)
            self._first_error = error_record(exc, primary_stage)
            manifest.update(status='failed', termination_reason=self._first_error['code'], first_error=self._first_error)
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.wait((pending,), timeout=.05)
                if not pending.done():
                    self._unsettled.append('read')
                    pending.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                elif not pending.cancelled():
                    pending.exception()
            # Independent cleanup allowance, never the expired capture deadline.
            for resource, name in ((tap, 'tap_close'), (metadata, 'metadata_close')):
                if resource is None:
                    continue
                record = {'action': name, 'timeout_s': self.limits.close_s}
                try:
                    await bounded(resource.close(), self.limits.close_s, stage=name, unsettled=self._unsettled)
                    record['status'] = 'local_call_returned'
                except BaseException as exc:
                    record.update(status='failed', error=error_record(exc, name))
                    if self._first_error is None and external_cancel is None:
                        self._first_error = {'code': 'cleanup_failed', 'stage': name, 'detail': record['error']}
                        manifest.update(status='failed', termination_reason='cleanup_failed', first_error=self._first_error)
                manifest['cleanup'].append(record)
            if self._unsettled and self._first_error is None and external_cancel is None:
                manifest.update(status='failed', termination_reason='cleanup_failed',
                                first_error={'code': 'cleanup_failed', 'reason': 'Cancellation-resistant tasks require owner process reap'})
            manifest['unsettled_tasks'] = self._unsettled
            manifest['target'].update(process_instance=tagged(self._instance),
                reason=None if self._instance is not None else 'Native instance unavailable; PID alone cannot establish trustworthy App attribution')
            manifest['attribution_usable'] = False  # Even stable identity alone does not prove event attribution.
            manifest['target_identity_observed_stable'] = self._trusted and len(self._snapshots) >= 2
            manifest['host_end_monotonic_ns'] = time.monotonic_ns()
            elapsed = manifest['host_end_monotonic_ns']-started
            manifest['observed_duration_ns'] = elapsed
            manifest['host_overhead'] = {'elapsed_ns': elapsed, 'cpu_time_ns': time.process_time_ns()-cpu_started,
                'peak_memory': host_peak_memory(), 'scope': 'Host process source.run including metadata/fsync/ACK/cleanup; excludes prior connection and SDK imports; not phone overhead',
                'throughput_bytes_per_second': manifest['bytes']*10**9/elapsed if elapsed else None}
            manifest['capture_window_elapsed_ns'] = (manifest.get('capture_end_monotonic_ns', time.monotonic_ns())
                - manifest['capture_start_monotonic_ns']) if 'capture_start_monotonic_ns' in manifest else None
            manifest['files'] = []
            for path in sorted(self.output.iterdir()):
                if path.name != 'manifest.json' and path.is_file():
                    h = hashlib.sha256()
                    with path.open('rb') as stream:
                        for block in iter(lambda: stream.read(65536), b''):
                            h.update(block)
                    manifest['files'].append({'file': path.name, 'bytes': path.stat().st_size, 'sha256': h.hexdigest()})
            actual_trace_bytes = (self.output/'trace.bin').stat().st_size if (self.output/'trace.bin').exists() else 0
            manifest['unindexed_trace_tail_bytes'] = max(0, actual_trace_bytes-manifest['bytes'])
            manifest['persistence_scope'] = 'Only chunks.jsonl references whose fsync completed are counted; an IO error may leave an explicitly reported unindexed trace tail'
            manifest['complete'] = manifest['status'] == 'complete'
            manifest['prefix_integrity'] = 'Verify trace.bin against fsynced chunks.jsonl; rejected incoming blocks never truncated into evidence'
            self._write_mapping('manifest.json', manifest)
        if external_cancel is not None:
            raise external_cancel
        return manifest


class SDKRawTap:
    """Pinned private hooks preserve first message; no SDK dump/parser/stackshot consumption."""
    def __init__(self, dvt, time_config, *, filters, sample_callstacks, fault=None):
        verify_sdk_contract()
        from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import CoreProfileSessionTap
        if sample_callstacks is not False:
            raise ValueError('callstacks forbidden')
        if type(filters) is not set or not 1 <= len(filters) <= 16 or any(
                type(v) is not int or v & 0xffff or not 0 < (v >> 24) < 255
                or not 0 <= ((v >> 16) & 255) < 255 for v in filters):
            raise ValueError('Explicit bounded class/subclass set required; all-event filters forbidden')
        self.tap = CoreProfileSessionTap(dvt, time_config, filters=filters, sample_callstacks=False)
        self.service = None
        self.provider=dvt
        from .frame_trace_runtime import frame_fault_for
        self.fault=frame_fault_for(dvt) if fault is None else fault

    async def start(self, *, confirm_commands=False, ingress=None, gap_marker=None):
        from .frame_trace_runtime import serial_frame_dispatch
        with serial_frame_dispatch(self.provider,self.fault, ingress=ingress, gap_marker=gap_marker):
            self.service = await self.tap._service_ref()
        # Bounded SDK receive queue. New channel is not started until after replacement.
        from pymobiledevice3.dtx import DTXQueue
        old = self.service.messages
        if old.qsize():
            raise TransportError('protocol_error', 'Unexpected pre-start data; refusing to discard it')
        class RawQueue(DTXQueue):
            closed = False

            def shutdown(self, immediate=False):
                # SDK11.32/Python3.12 appends a sentinel with put_nowait even
                # when full. Preserve the queued prefix and expose EOF after drain.
                self.closed = True
                try:
                    super().shutdown(immediate=False)
                except asyncio.QueueFull:
                    pass

            async def get(self):
                if self.closed and self.empty():
                    raise EOFError('CoreProfile SDK queue closed after buffered prefix')
                return await super().get()

        self.service.messages = RawQueue(maxsize=2)
        if ingress is not None:
            self.service._channel._perfcollect_coreprofile_ingress = ingress
            ingress.gap_sink = self.service.messages.put
        if confirm_commands:
            channel = self.service._channel
            await channel.invoke('setConfig:', self.tap._config, expects_reply=True)
            await channel.invoke('start', expects_reply=True)
        else:
            await self.service.set_config_(self.tap._config)
            await self.service.start()
        # Keep asynchronous source notices separate from the correlated replies.
        # All received data including bplist,
        # headers, stackshot and empty blocks is persisted without interpretation.

    async def read(self):
        return await self.service.messages.get()

    async def close(self):
        try:
            if self.service is not None:
                await self.service.stop()  # never _service_ref(): do not reconnect during cleanup
        finally:
            try:
                if self.tap._channel is not None:
                    await self.tap._channel.close()
            finally:self.fault.restore()


class SDKMetadata:
    def __init__(self, dvt, *, app_id, pid):
        verify_sdk_contract()
        from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
        from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl
        self.dvt, self.app_id, self.pid = dvt, app_id, pid
        self.info, self.control = DeviceInfo(dvt), ProcessControl(dvt)

    async def open(self):
        await self.info.connect()
        await self.control.connect()

    async def codes(self):
        # DeviceInfo.trace_codes/get_trace_codes discard duplicate lines and parse errors.
        return await self.info.service.trace_codes_file()

    async def time_config(self):
        values = await self.info.mach_time_info()
        config = {'native_mach_time_info': tagged(values), 'numer': None, 'denom': None, 'mach_absolute_time': None}
        if isinstance(values, (list, tuple)) and len(values) >= 3:
            config.update(mach_absolute_time=values[0], numer=values[1], denom=values[2])
        # No default epoch/timezone zeros, no float multiplication to fake integer precision.
        lockdown = getattr(self.dvt, 'lockdown', None)
        all_values = getattr(lockdown, 'all_values', {})
        config['native_TimeIntervalSince1970'] = all_values.get('TimeIntervalSince1970')
        config['native_TimeZoneOffsetFromUTC'] = all_values.get('TimeZoneOffsetFromUTC')
        return config

    async def snapshot(self):
        bound = await self.control.process_identifier_for_bundle_identifier(self.app_id)
        # Avoid SDK proclist(), which normalizes startDate through datetime/float.
        rows = await self.info.service.running_processes()
        if not isinstance(rows, list) or len(rows) > 4096:
            raise TransportError('budget_exceeded', 'Native process-list shape/count unsupported')
        processes = []
        for row in rows:
            if not isinstance(row, dict) or row.get('pid') != self.pid:
                continue
            native_id = {k: row[k] for k in ('uniqueID', 'startAbsTime') if k in row
                         and type(row[k]) in (str, int) and row[k] != ''}
            processes.append({'pid': self.pid, 'name': row.get('name') if type(row.get('name')) is str else None,
                'app_id': self.app_id if bound == self.pid else None,
                'process_instance': {'source': 'DeviceInfo.runningProcesses', 'native_fields': native_id} if native_id else None,
                'instance_reason': None if native_id else 'No reviewed uniqueID/startAbsTime native field; startDate not coerced into instance',
                'threads': None, 'threads_reason': 'DeviceInfo has no reviewed thread mapping method; raw stackshot left for decoder'})
        return {'bundle_pid': bound, 'processes': processes, 'related_render_processes': None,
                'related_render_reason': 'Not inferred from names or global display events'}

    async def close(self):
        # Two owned channels; DVT/USB/RSD belong to the caller.
        errors = []
        for obj in (self.control, self.info):
            try:
                await obj.close()
            except BaseException as exc:
                errors.append(type(exc).__name__)
        if errors:
            raise TransportError('cleanup_failed', 'Metadata channel close failed', evidence={'error_types': errors})
