"""Finite caller-owned DVT Activity + 1Hz Sysmon diagnostic; no provider opener.

Only the outer worker may open/close USB/RSD/DVT and audit its final wire state.
The two tap gates are installed Sysmon then Activity and released in reverse order.
"""
import asyncio
import base64
from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import time

from . import activity_frame_probe as activity
from . import frame_presented_stats as stats
from .sysmon_profiles import schema_names, standard_tap_schema
from .sdk_contract import verify_sources

MAX_CANDIDATES = 4


def encode_sdk(value):
    """Pinned Foundation decoded types, recursively retained without UTC/coercion."""
    from pymobiledevice3.dtx.ns_types import NSMutableArray, NSDate, NSUUID
    import math
    nodes = 0
    def visit(item, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > 20000 or depth > 32:raise ValueError('SDK snapshot node/depth budget')
        kind = type(item)
        if item is None or kind in (int, bool):return item
        if kind is str:
            if len(item) > 256 * 1024:raise ValueError('SDK string budget')
            return item
        if kind is float:
            if not math.isfinite(item):raise ValueError('Nonfinite SDK value')
            return item
        if kind is bytes:
            if len(item) > 256 * 1024:raise ValueError('SDK byte budget')
            return {'$type':'bytes','base64':base64.b64encode(item).decode('ascii')}
        if kind in (list, tuple, NSMutableArray):
            return {'$type':kind.__name__, 'items':[visit(x, depth+1) for x in item]}
        if kind is dict:
            # SDK NSKeyedArchive NSDictionary decodes to exact dict; keep typed keys.
            return {'$type':'dict','items':[[visit(k, depth+1),visit(v, depth+1)] for k,v in item.items()]}
        if kind is NSDate:return {'$type':'NSDate','raw_timestamp':visit(item.timestamp,depth+1),'epoch':'SDK Cocoa epoch; no UTC conversion'}
        if kind is NSUUID:return {'$type':'NSUUID','bytes_hex':item.bytes.hex()}
        raise ValueError('Unsupported SDK type: ' + kind.__module__ + '.' + kind.__qualname__)
    return visit(value)


class StartupAudit:
    """Observe existing RPC send/reply, no extra RPC, no fixed channel numbers."""
    def __init__(self, connection):
        self.connection, self.events, self.pending, self.omitted = connection, [], {}, 0
        self.bytes = 0
        self.reader_error = None
        self.previous = {k:connection.__dict__.get(k) for k in ('send_dispatch','_wait_for_reply','_normalize_reader_exception')}
        send, wait = connection.send_dispatch, connection._wait_for_reply
        async def observed_send(channel_code, method, args, expects_reply=True, **kw):
            code = channel_code
            fields = {'channel_code':code,'method':method,'expects_reply':expects_reply}
            if method == '_requestChannelWithCode:identifier:':fields.update(requested_code=int(args[0]),identifier=args[1])
            if method == 'setConfig:':fields['config'] = args[0]
            self.record('RPC_send_begin', **fields)
            try:identifier = await send(code, method, args, expects_reply=expects_reply, **kw)
            except Exception as exc:self.record('RPC_send_failed', **fields, error=error(exc));raise
            if expects_reply and len(self.pending)<64:self.pending[identifier] = {'channel_code':code,'method':method}
            self.record('RPC_local_send_returned', message_id=identifier, **fields)
            return identifier
        async def observed_wait(identifier, *args, **kw):
            fields = self.pending.pop(identifier, {'method':'unobserved_send'})
            try:reply = await wait(identifier, *args, **kw)
            except Exception as exc:self.record('RPC_reply_failed', message_id=identifier, **fields, error=error(exc));raise
            self.record('RPC_reply_received', message_id=identifier, **fields)
            return reply
        connection.send_dispatch, connection._wait_for_reply = observed_send, observed_wait
        normalize = connection._normalize_reader_exception
        def observed_reader(exc):
            if self.reader_error is None:self.reader_error=error(exc)
            self.record('reader_exception', error=error(exc))
            return normalize(exc)
        connection._normalize_reader_exception=observed_reader

    def record(self, phase, **fields):
        if len(self.events) >= 64:self.omitted += 1;return
        event = {'phase':phase,'host_monotonic_ns':time.monotonic_ns(),'host_perf_counter_ns':time.perf_counter_ns(),**fields}
        size = len(json_bytes(event, 8192))
        if self.bytes+size>24*1024:self.omitted+=1;return
        self.bytes += size
        self.events.append(event)

    def close(self):
        self.record('observer_release', connection_closed=self.connection._closed,
                    channels=[{'code':c.code,'identifier':c.identifier,'closed':c._closed} for c in list(self.connection._channels.values())[:12]])
        for key, prior in self.previous.items():
            if prior is None:self.connection.__dict__.pop(key,None)
            else:setattr(self.connection,key,prior)
        return {'events':self.events,'events_omitted':self.omitted,'event_bytes':self.bytes,'event_byte_limit':24*1024,
                'reader_error':self.reader_error,'remote_EOF_cause':'unknown'}


class BorrowedDvt:
    """SDK service.connect may check readiness, but may never reopen transport."""
    def __init__(self, owner):
        self.dtx = owner.dtx  # Pinned provider property has no I/O.
        self.check()

    def check(self):
        ready = getattr(self.dtx, '_handshake_done', None)
        if getattr(self.dtx, '_closed', True) is not False or ready is None or not ready.done() or ready.cancelled() or ready.exception() is not None:
            raise ValueError('Already connected, live caller-owned DVT required; no reconnect')

    async def connect(self):
        self.check()


class _IdlePreparedActivity:
    """Explicit isolation control: keep channel/gate/reader, omit config/start."""
    def __init__(self, session):
        self.session = session

    def __getattr__(self, name):
        return getattr(self.session, name)

    async def start(self):
        await self.session.prepare()
        self.session.install_read_gate()
        self.session.trace_stop('diagnostic_idle_no_config_or_start')


def error(exc):
    return {'type': type(exc).__name__, 'code': getattr(exc, 'code', 'diagnostic_error'),
            'reason': str(exc)[:512], 'host_monotonic_ns': time.monotonic_ns()}


def json_bytes(value, limit=None):
    parts, size = [], 1
    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(value):
        part = chunk.encode('utf-8');size += len(part)
        if limit is not None and size > limit:
            raise activity.ProbeError('budget_exceeded', 'Serialized diagnostic byte budget', stage='output')
        parts.append(part)
    return b''.join(parts) + b'\n'


@dataclass(frozen=True)
class MemoryLimits:
    packet_bytes: int = 256 * 1024
    raw_bytes: int = 2 * 1024**2
    packets: int = 64
    rows: int = 128
    points: int = 128
    projection_bytes: int = 512 * 1024
    setup_s: float = 4
    close_s: float = 2

    def __post_init__(self):
        ceilings = {'packet_bytes': 256 * 1024, 'raw_bytes': 2 * 1024**2, 'packets': 64,
                    'rows': 128, 'points': 128, 'projection_bytes': 512 * 1024, 'setup_s': 4, 'close_s': 2}
        for key, upper in ceilings.items():
            value = getattr(self, key)
            numeric = type(value) in (int, float) if key.endswith('_s') else type(value) is int
            if not numeric or not 0 < value <= upper:
                raise ValueError('Invalid memory bound: ' + key)


class Ledger:
    """Fsynced bounded append; receiver ACK is separate from local confirmation."""
    def __init__(self, root, name, limit, record_limit):
        self.path = root / name
        self.file = self.path.open('xb')
        self.limit, self.record_limit = limit, record_limit
        self.offset = self.count = 0

    def append(self, value):
        raw = json_bytes(value, min(self.record_limit, self.limit - self.offset))
        if len(raw) > self.record_limit or self.offset + len(raw) > self.limit:
            raise activity.ProbeError('budget_exceeded', 'Diagnostic ledger byte budget', stage='output')
        self.file.write(raw)
        self.file.flush()
        os.fsync(self.file.fileno())
        ref = {'file': self.path.name, 'offset': self.offset, 'length': len(raw),
               'sha256': hashlib.sha256(raw).hexdigest(), 'seq': self.count + 1}
        self.offset += len(raw)
        self.count += 1
        return ref

    def close(self):
        self.file.close()


def validate_candidates(candidates):
    if type(candidates) is not list or not 1 <= len(candidates) <= MAX_CANDIDATES:
        raise ValueError('One to four discovered candidates required')
    pids = []
    for c in candidates:
        if type(c) is not dict or type(c.get('pid')) is not int or not 0 < c['pid'] < 2**31:
            raise ValueError('Invalid candidate PID')
        ref = c.get('discovery_ref')
        if type(ref) is not dict or type(ref.get('file')) is not str or not ref['file'] or \
                type(ref.get('sha256')) is not str or len(ref['sha256']) != 64 or \
                any(x not in '0123456789abcdef' for x in ref['sha256']):
            raise ValueError('Candidate needs a saved discovery reference')
        if type(c.get('native_instance', {})) is not dict:raise ValueError('Invalid candidate identity')
        pids.append(c['pid'])
    if len(set(pids)) != len(pids):
        raise ValueError('Duplicate candidate PID')
    return pids


def select_candidates(rows, bound_pid, *, selected_pids=()):
    """Raw runningProcesses snapshot, no name-based child/ownership inference."""
    if type(bound_pid) is not int or not 0 < bound_pid < 2**31:
        raise ValueError('Bundle has no running PID; app will not be launched')
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ValueError('Invalid bounded runningProcesses snapshot')
    wanted = [bound_pid] + [p for p in selected_pids if p != bound_pid]
    if len(wanted) > MAX_CANDIDATES or len(set(wanted)) != len(wanted):
        raise ValueError('At most four unique candidates')
    result = []
    for pid in wanted:
        if type(pid) is not int or not 0 < pid < 2**31:raise ValueError('Invalid selected PID')
        hits = [r for r in rows if isinstance(r, dict) and type(r.get('pid')) is int and r['pid'] == pid]
        if len(hits) != 1:raise ValueError('Selected PID missing/ambiguous in process snapshot')
        row = hits[0]
        from .fps_candidates import process_fields
        result.append({'pid': pid, **process_fields(row),
            'native_instance': {k: row[k] for k in ('uniqueID', 'startAbsTime') if k in row},
            'binding': 'bundle_pid_snapshot' if pid == bound_pid else 'explicit_selection_from_runningProcesses',
            'relationship_to_bundle': 'bundle_resolution' if pid == bound_pid else 'unknown',
            'miniapp_ownership': 'unknown'})
    return result


def _process_inventory(rows):
    inventory = []
    size = len(b'[]\n')
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or type(row.get('pid')) is not int:
            continue
        item = {'pid':row['pid'],'name':row.get('name'),'raw_row_index':index}
        # Compact JSON adds only the item bytes and an inter-item comma.
        size += len(json_bytes(item)) - 1 + bool(inventory)
        if size > 32 * 1024:
            break
        inventory.append(item)
    return inventory


async def discover_owned(dvt, output, *, app_id='com.tencent.xin', selected_pids=(), timings=None):
    """Caller-authorized read-only snapshot. Never called implicitly by capture."""
    verify_started=time.perf_counter_ns()
    activity.verify_sdk_contract()
    verify_sources()
    if timings is not None:timings['host_verify_wall_ns']=time.perf_counter_ns()-verify_started
    dvt = BorrowedDvt(dvt)
    from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
    from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl
    info, control = DeviceInfo(dvt), ProcessControl(dvt)
    root = Path(output)
    root.mkdir(exist_ok=False)
    ledger = Ledger(root, 'process-discovery.jsonl', 256 * 1024, 256 * 1024)
    try:
        async with asyncio.timeout(4):
            started=time.perf_counter_ns()
            await info.connect(); await control.connect()
            connected=time.perf_counter_ns()
            pid = await control.process_identifier_for_bundle_identifier(app_id)
            bundle_checked=time.perf_counter_ns()
            # Avoid proclist(): it transforms startDate via datetime/float.
            rows = await info.service.running_processes()
            if timings is not None:timings.update(
                connect_wall_ns=connected-started,bundle_pid_wall_ns=bundle_checked-connected,
                running_processes_wall_ns=time.perf_counter_ns()-bundle_checked)
        archive_started=time.perf_counter_ns()
        encoded = encode_sdk(rows)
        ref = ledger.append({'app_id': app_id, 'bundle_pid': pid, 'host_monotonic_ns': time.monotonic_ns(),
                             'native_running_processes': encoded, 'omissions': []})
        candidates = select_candidates(rows, pid, selected_pids=selected_pids)
        for c in candidates:c['discovery_ref'] = {**ref, 'directory': str(root.resolve())}
        inventory = _process_inventory(rows)
        result = {'app_id': app_id, 'candidates': candidates, 'discovery_ref': ref, 'native_omissions': [],
                'raw_process_count':len(rows),'process_inventory':inventory,'inventory_complete':len(inventory)==len(rows),
                'complete_child_process_discovery': False,
                'boundary': 'runningProcesses snapshot only; no reviewed miniapp-to-render-process mapping'}
        with (root / 'candidates.json').open('xb') as stream:
            stream.write(json_bytes(result, 64 * 1024));stream.flush();os.fsync(stream.fileno())
        if timings is not None:timings['host_snapshot_archive_wall_ns']=time.perf_counter_ns()-archive_started
        return result
    finally:
        ledger.close()
        # These service wrappers do not own the DVT provider.
        close_started=time.perf_counter_ns()
        try:
            async with asyncio.timeout(2):await control.close()
        finally:
            async with asyncio.timeout(2):await info.close()
        if timings is not None:timings['close_metadata_channels_wall_ns']=time.perf_counter_ns()-close_started


class Projector:
    def __init__(self, root, source, emit, *, byte_limit=512 * 1024, points=128):
        self.source, self.emit = source, emit
        self.ledger = Ledger(root, source + '-points.jsonl', byte_limit, 32 * 1024)
        self.max_points, self.acked = points, 0
        self.available_confirmed = self.available_acked = 0

    def publish(self, point):
        if self.ledger.count >= self.max_points:
            raise activity.ProbeError('budget_exceeded', 'Diagnostic point budget', stage=self.source)
        point = {'source': self.source, 'source_point_seq': self.ledger.count + 1,
                 'host_projected_monotonic_ns': time.monotonic_ns(), **point}
        ref = self.ledger.append(point)
        available = point.get('status') == 'available' and point.get('value') is not None
        self.available_confirmed += available
        # A caller must explicitly acknowledge successful consumption; no implicit ACK.
        if self.emit({**point, 'projection_ref': ref}) is not True:
            raise activity.ProbeError('receiver_unacknowledged', 'Point receiver did not return True', stage=self.source)
        self.acked += 1
        self.available_acked += available

    def state(self):
        return {'confirmed_points': self.ledger.count, 'ACKed_points': self.acked,
                'confirmed_projection_bytes': self.ledger.offset,
                'available_confirmed_points': self.available_confirmed, 'available_ACKed_points': self.available_acked,
                'metric_coverage': 'observed_values' if self.available_acked else 'no_usable_values'}


class FrameProjection:
    def __init__(self, sink, pid, *, candidate=None, invalid_pids=None):
        self.sink, self.pid = sink, pid
        self.candidate = candidate
        self.invalid_pids = invalid_pids if invalid_pids is not None else set()
        self.records, self.seen = [], set()

    def accept(self, event):
        if event.get('role') != 'record':return
        row = event['native']
        if row['pid'] != self.pid:raise ValueError('Native process filter mismatch')
        if len(self.records) >= 256:raise ValueError('Frame record budget')
        self.records.append(row)
        for window in stats.analyze_windows(self.records, stats.Limits())['windows']:
            key = (tuple(window['emitter_group']), window['begin_row'], window['end_row'])
            if key in self.seen:continue
            self.seen.add(key)
            value = window.get('conditional_Frames_per_second_candidate')
            invalid = self.pid in self.invalid_pids
            self.sink.publish({'pid': self.pid, 'metric': 'experimental.app_frame_statistics_fps',
                'value': value['approximation'] if value and not invalid else None, 'unit': 'frames/s',
                'status': 'process_instance_changed_or_dead' if invalid else ('available' if value else 'missing_clock_or_pair'),
                'process_discovery_ref': self.candidate.get('discovery_ref') if self.candidate else None,
                'native_process_hash': row.get('native_process_hash'),
                'scope': 'native_process_and_emitter_group', 'window': window,
                'semantics': 'Frames count / native encoded window with observed timebase; experimental',
                'baseline_subtracted': False, 'actual_drawable_presentation_verified': False,
                'Jank': None, 'raw_ref_directory': 'activity'})


class MemoryProjection:
    def __init__(self, sink, candidates, attributes):
        self.sink, self.attributes = sink, attributes
        self.candidates = {c['pid']: c for c in candidates}
        # Do not equate DeviceInfo and Sysmon identity fields merely by name.
        self.identities = {pid: {} for pid in self.candidates}
        self.invalid = set()

    def accept(self, row, ref, observed_ns):
        if not isinstance(row, dict):raise ValueError('Sysmon row must be a mapping')
        if 'Processes' not in row:return
        processes = row['Processes']
        if not isinstance(processes, dict):raise ValueError('Processes must be a mapping')
        dead = row.get('DeadProcesses', []) if type(row.get('Type')) is int and row['Type'] == 5 else []
        if not isinstance(dead, list) or any(type(x) is not int or x <= 0 for x in dead):raise ValueError('Invalid lifecycle list')
        for pid, candidate in self.candidates.items():
            matches = [v for k, v in processes.items() if (type(k) is int and k == pid) or (type(k) is str and k == str(pid))]
            status, value, identity = 'missing_process_row', None, {}
            if len(matches) > 1:raise ValueError('Ambiguous native PID keys')
            if pid in dead and matches:raise ValueError('PID simultaneously present and dead')
            if matches:
                if not isinstance(matches[0], (list, tuple)) or len(matches[0]) != len(self.attributes):raise ValueError('Process schema mismatch')
                fields = dict(zip(self.attributes, matches[0]))
                if type(fields.get('pid')) is not int or fields['pid'] != pid:raise ValueError('PID field mismatch')
                identity = {k: fields[k] for k in ('uniqueID', 'startAbsTime') if fields.get(k) is not None}
                prior = self.identities[pid]
                if any(k in prior and prior[k] != v for k, v in identity.items()):self.invalid.add(pid)
                if pid not in self.invalid:self.identities[pid].update(identity)
                value = fields.get('physFootprint')
                if value is not None and (type(value) is not int or not 0 <= value < 2**64):raise ValueError('Invalid byte footprint')
                status = 'available' if value is not None else 'missing_native_value'
            if pid in dead:self.invalid.add(pid)
            if pid in self.invalid:status, value = 'process_instance_changed_or_dead', None
            self.sink.publish({'pid': pid, 'metric': 'memory.phys_footprint_bytes', 'value': value, 'unit': 'bytes',
                'native_field': 'physFootprint', 'status': status, 'native_instance': identity,
                'native_instance_source': 'Sysmon', 'discovery_native_instance': candidate.get('native_instance', {}),
                'cross_source_instance_equivalence': 'unknown',
                'process_discovery_ref': candidate['discovery_ref'], 'raw_ref': ref,
                'host_received_monotonic_ns': observed_ns,
                'native_window': {k: row[k] for k in ('StartMachAbsTime', 'EndMachAbsTime', 'Type') if k in row},
                'clock_domain': 'Sysmon native fields retained; not equated to Activity ticks',
                'scope': 'process', 'miniapp_exclusive_memory': False, 'Laya_resource_memory': False,
                'baseline_subtracted': False})


def _decode_packet(kind, payload):
    if kind == 'plist':return payload
    if kind != 'data' or type(payload) is not bytes:raise ValueError('Unknown Sysmon message kind')
    from bpylist2 import archiver
    return archiver.unarchive(payload)  # Errors are terminal; SDK's silent skip is not used.


def _rows(packet):
    from .native_packets import control_classification
    if control_classification(packet) is not None:return []
    if type(packet) is dict:return [packet]
    if isinstance(packet, (list, tuple)) and len(packet) <= 128:return packet
    raise ValueError('Unsupported Sysmon batch')


async def _memory_receive(session, raw, projection, started, activity_done, stop_event, duration, limits, state):
    rows = 0
    end = None
    async def accept(kind, payload):
        nonlocal rows
        if raw.count >= limits.packets:raise ValueError('Sysmon packet count budget')
        if kind == 'data' and (type(payload) is not bytes or len(payload) > limits.packet_bytes):
            raise ValueError('Sysmon DATA byte budget/type')
        observed = time.monotonic_ns()
        observed_perf = time.perf_counter_ns()
        encoded = encode_sdk(payload)
        ref = raw.append({'source_packet_seq': raw.count + 1, 'kind': kind, 'host_received_monotonic_ns': observed,
                          'host_received_perf_counter_ns': observed_perf, 'payload': encoded})
        state['confirmed_raw_packets'], state['confirmed_raw_bytes'] = raw.count, raw.offset
        packet = _decode_packet(kind, payload)
        if type(packet) is dict and set(packet)=={'k','tv'} and type(packet['k']) is int and packet['k']==0 and packet['tv']==65536:
            state['startup_control']={'source_packet_seq':raw.count,'host_received_monotonic_ns':observed,
                'host_received_perf_counter_ns':observed_perf,'meaning':'observed k0/tv65536 control; not a performance point or confirmed sampling readiness'}
        for index, row in enumerate(_rows(packet)):
            rows += 1
            if rows > limits.rows:raise ValueError('Sysmon row budget')
            projection.accept(row, {**ref, 'row_index': index}, observed)
    try:
        while True:
            if (started.is_set() or activity_done.is_set()) and end is None:
                end = time.monotonic() + duration
                state['shared_window_observed_host_ns'] = time.monotonic_ns()
            if (end is not None and time.monotonic() >= end) or (stop_event and stop_event.is_set()):break
            try:kind, payload = await asyncio.wait_for(session.read(), .02)
            except TimeoutError:continue
            await accept(kind, payload)
        state['status'] = 'completed'
    except Exception as exc:
        state['status'], state['error'] = 'failed', error(exc)
    finally:
        # Consumers stay live until cancel reply and owned queues drain, even on failure.
        state['stop_cutoff'] = {'host_monotonic_ns': time.monotonic_ns(), 'last_source_seq': raw.count}
        closing = asyncio.create_task(asyncio.wait_for(session.stop_receiving(), limits.close_s))
        try:
            while not closing.done() or session.has_stop_tail_pending():
                try:kind, payload = await asyncio.wait_for(session.read(), .02)
                except TimeoutError:continue
                except Exception as exc:
                    if isinstance(exc, EOFError) or type(exc).__name__ in ('QueueShutDown', 'QueueShutDownError'):
                        await closing;break
                    raise
                if state['status'] == 'completed':await accept(kind, payload)
                else:
                    # Failure cannot restore normal point delivery; retain bounded raw tail.
                    if raw.count >= limits.packets:raise ValueError('Sysmon tail packet budget')
                    encoded = encode_sdk(payload)
                    raw.append({'source_packet_seq': raw.count + 1, 'kind': kind, 'payload': encoded,
                                'host_received_monotonic_ns': time.monotonic_ns(), 'after_source_failure': True})
            await closing
        except Exception as exc:
            state['status'] = 'failed'
            state['close_error'] = error(exc)
        finally:
            if not closing.done():closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            state['confirmed_raw_packets'], state['confirmed_raw_bytes'] = raw.count, raw.offset


async def _run_owned(dvt, config, *, candidates, emit, stop_event=None, memory_limits=None, _fixtures=None, startup_plan='existing_order', activate_activity=True):
    """One caller-owned worker/DVT. emit(point) MUST synchronously return True.

    _fixtures is only for explicit synthetic offline tests. This function has no
    USB/RSD/provider construction path. Caller imposes a 45s process deadline.
    """
    pids = validate_candidates(candidates)
    if startup_plan not in ('existing_order','channels_before_start'):raise ValueError('Unknown startup plan')
    if type(activate_activity) is not bool:raise ValueError('activate_activity must be bool')
    if not activate_activity and (startup_plan!='channels_before_start' or _fixtures is not None):
        raise ValueError('Idle Activity control requires real preacquired SDK channels')
    if _fixtures is not None and startup_plan!='existing_order':raise ValueError('Startup comparison requires actual SDK channel acquisition')
    activity.validate_capture(config)
    if config['pid'] not in pids:raise ValueError('Activity PID must be a discovered candidate')
    if config.get('derivation_backend') != 'native-frames-v1':raise ValueError('Native backend required')
    if _fixtures is not None and config.get('synthetic') is not True:raise ValueError('Fixtures require synthetic=True')
    # Local native checks BEFORE any source query/start, including Sysmon.
    from .native_activity_decoder import NativeDerivation
    preflight = NativeDerivation(config, activity.Limits(**config.get('limits', {})))
    preflight.close()
    if _fixtures is None:
        activity.verify_sdk_contract();verify_sources()
        dvt = BorrowedDvt(dvt)
    root = Path(config['output']);root.mkdir(exist_ok=False)
    limits = memory_limits or MemoryLimits()
    mem_sink = Projector(root, 'sysmon', emit, byte_limit=limits.projection_bytes, points=limits.points)
    frame_sink = Projector(root, 'frames', emit, points=128)
    raw = Ledger(root, 'sysmon-raw.jsonl', limits.raw_bytes, limits.packet_bytes)
    invalid_pids = set()
    frame_projection = FrameProjection(frame_sink, config['pid'], invalid_pids=invalid_pids,
                                      candidate=next(c for c in candidates if c['pid'] == config['pid']))
    started, activity_done = asyncio.Event(), asyncio.Event()
    state = {'status': 'not_started'}
    result = {'schema': 'ios-app-sync-diagnostic-v1', 'candidates': candidates, 'synthetic': bool(_fixtures),
              'same_owned_DVT': True, 'memory': state, 'outer_provider_cleanup': 'caller_owned_pending',
              'startup_plan':startup_plan,
              'activity_config_and_start_requested':activate_activity,
              'budgets': {'Activity': vars(activity.Limits(**config.get('limits', {}))),
                          'Sysmon': asdict(limits), 'frames_projection_bytes': 512 * 1024,
                          'manifest_bytes': 64 * 1024, 'candidate_limit': MAX_CANDIDATES},
              'initial_FPS_integration': 'experimental_process_frame_statistics', 'Jank': 'deferred'}
    result['time_alignment'] = {'host_clock': 'same worker time.monotonic_ns',
        'activity_start': 'activity.source_started', 'Sysmon_prelude_retained': True,
        'native_clock_equivalence': 'not_assumed', 'projection_time_includes_pipeline_latency': True}
    session = task = frame_session = None
    unexpected_activity_events = 0
    audit = StartupAudit(dvt.dtx) if hasattr(dvt,'dtx') else None
    try:
        try:
            if _fixtures is None:
                from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
                from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
                info = DeviceInfo(dvt)
                try:
                    async with asyncio.timeout(limits.setup_s):
                        await info.connect()
                        attributes = schema_names(list(await info.sysmon_process_attributes()), 'process')
                finally:
                    async with asyncio.timeout(limits.close_s):await info.close()
                if not {'pid', 'physFootprint'} <= set(attributes):raise ValueError('Missing Sysmon pid/physFootprint schema')
                selected = [k for k in ('pid', 'physFootprint', 'uniqueID', 'startAbsTime') if k in attributes]
                tap = Sysmontap(dvt, selected, [], interval_ms=1000)
                standard_tap_schema(tap, selected, 1000)
                tap._config = {**tap._config, 'ur': 1000}
                standard_tap_schema(tap, selected, 1000, update_rate_ms=1000)
                session = activity._make_sdk_session(dvt, activity.Limits(), python_parser=False)
                session.tap = tap  # Same bounded tap lifecycle; parser is disabled.
            else:
                session, selected = _fixtures['memory'], _fixtures['attributes']
            state['process_attributes'] = selected
            state['profile'] = 'existing_minimal_paced_1000ms_ur1000'
            if startup_plan=='channels_before_start':
                # Only reorder channel acquisition ahead of Sysmon config/start.
                # Neither source is configured or started here; no retry/fallback.
                frame_session=activity._make_sdk_session(dvt, activity.Limits(**config.get('limits',{})),python_parser=False)
                try:
                    async with asyncio.timeout(limits.setup_s):
                        await session.prepare()
                        await frame_session.prepare()
                except Exception as exc:
                    state['preacquire_error']=error(exc)
                    if not frame_session.prepare_attempted:
                        frame_session.prepare_attempted=True
                        frame_session.prepare_error=exc
                    # run_capture records the cached first source-open error,
                    # without another RPC. Do not start Sysmon on a broken link.
                    raise
            async with asyncio.timeout(limits.setup_s):await session.start()
            state['status'] = 'capturing'
            projection = MemoryProjection(mem_sink, candidates, selected)
            projection.invalid = invalid_pids
            task = asyncio.create_task(_memory_receive(session, raw, projection, started, activity_done, stop_event,
                        config.get('limits', {}).get('duration_s', 10), limits, state))
        except Exception as exc:
            state['status'], state['error'] = 'failed', error(exc)
        ac = {**config, 'output': str(root / 'activity')}
        def consume_activity(event):
            nonlocal unexpected_activity_events
            if activate_activity:frame_projection.accept(event)
            else:unexpected_activity_events += 1  # Native events remain durably stored/ACKed, never publish FPS here.
        try:
            if _fixtures is None:
                owned_source=frame_session if activate_activity else _IdlePreparedActivity(frame_session)
                result['activity'] = await activity.run_capture(ac, emit=consume_activity, stop_event=stop_event,
                                            owned_provider=dvt, source_started=started, owned_session=owned_source)
            else:
                result['activity'] = await activity.run_capture(ac, emit=frame_projection.accept, stop_event=stop_event,
                        session_factory=lambda provider, bound: _fixtures['activity'], source_started=started)
        except Exception as exc:
            result['activity'] = {'status': 'failed', 'error': error(exc)}
        finally:activity_done.set()
        if task is not None:await task
    finally:
        if task is not None and not task.done():
            task.cancel();await asyncio.gather(task, return_exceptions=True)
        if session is not None:
            try:
                async with asyncio.timeout(limits.close_s):await session.close()
            except Exception as exc:state['status'], state['cleanup_error'] = 'failed', error(exc)
            # Activity is finished; now release the earlier-installed Sysmon gate.
            if hasattr(session, 'cleanup_observers'):
                session.cleanup_observers()
                state['termination'] = {'integrity': session.stop_integrity, 'events': session.stop_trace}
                if session.source_error is not None:
                    state['status'], state['source_error'] = 'failed', session.source_error
        if audit is not None:result['startup_audit'] = audit.close()
        state.update(mem_sink.state())
        result['frames'] = frame_sink.state()
        if not activate_activity:
            result['frames']['metric_requested']=False
            result['isolation_control']={'Activity_channel_kept':True,'Activity_config_and_start_sent':False,
                'unexpected_native_activity_events':unexpected_activity_events,
                'outcome':'sysmon_value_observed' if state['available_ACKed_points'] else 'no_usable_sysmon_value',
                'full_FPS_acceptance':False}
        result['status'] = 'local_sources_completed' if state['status'] == 'completed' and result.get('activity', {}).get('status') == 'completed' else 'failed'
        result['final_acceptance'] = 'pending_outer_cleanup_and_stderr_audit'
        raw.close();mem_sink.ledger.close();frame_sink.ledger.close()
        data = json_bytes(result, 64 * 1024)
        with (root / 'sync-manifest.json').open('xb') as stream:
            stream.write(data);stream.flush();os.fsync(stream.fileno())
    return result


async def run_owned(dvt, config, *, candidates, emit, stop_event=None, memory_limits=None, _fixtures=None, startup_plan='existing_order', activate_activity=True):
    """Finite soft 40s call; outer worker retains its hard 45s process deadline."""
    if getattr(dvt, '_perfcollect_app_sync_active', False):raise ValueError('One diagnostic per owned DVT')
    dvt._perfcollect_app_sync_active = True
    try:
        async with asyncio.timeout(40):
            return await _run_owned(dvt, config, candidates=candidates, emit=emit, stop_event=stop_event,
                                    memory_limits=memory_limits, _fixtures=_fixtures,startup_plan=startup_plan,activate_activity=activate_activity)
    finally:
        del dvt._perfcollect_app_sync_active


def replay_candidates(source, candidates):
    """Sequential C replays of SAME confirmed Activity source, at most four PIDs."""
    from .native_activity_decoder import capture_frame_stats
    pids = validate_candidates(candidates)
    result = []
    for pid in pids:
        view = capture_frame_stats(source, pid)
        result.append({'pid': pid, 'decode_status': view['decode_status'], 'coverage': view['status'],
            'error': view['error'], 'windows': view['window_analysis']['windows'],
            'metadata': view['metadata'], 'metrics': view['metrics'],
            'source_hashes': view['source_hashes_after'], 'new_device_capture': False,
            'no_observation_means_zero': False})
    return result
