"""Bounded live host queue projection from the already-owned Activity tap."""
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import queue
import threading

from .frame_ownership_audit import fields
from .frame_presented_stats import pid_of, text
from .frame_queue_evidence import EnqueueWindowStream
from .temperature_sidecar import _checked_directory, _load, _persist, _regular_reader
from .window_fps_p95 import FrameScope

DIRECTORY = 'host-enqueue'
WINDOWS_FILE = 'windows.jsonl'
COMMITS_FILE = 'commits.jsonl'
REPORT_FILE = 'report.json'
MAX_WINDOWS_BYTES = 16 * 1024 * 1024
MAX_COMMITS_BYTES = 2 * 1024 * 1024
MAX_WINDOWS = 12000
MAX_RECORD_BYTES = 32 * 1024
MAX_QUEUE_EVENTS = 512
MAX_QUEUES = 32
MAX_PENDING_WINDOWS = 16
WRITER_STOP_S = 1.5
METRIC_UNITS = {'fps.enqueue': 'fps', 'fps.enqueue_instant_p95': 'fps', 'frame_time.enqueue_p95_ms': 'ms',
                'jank.enqueue_count': 'count', 'jank.enqueue_big_count': 'count', 'jank.enqueue_stutter_ratio': 'ratio'}


def descriptor(status):
    return {'status': status, 'relative_to': 'continuous_parent', 'directory': DIRECTORY,
            'windows_file': WINDOWS_FILE, 'commits_file': COMMITS_FILE, 'report_file': REPORT_FILE,
            'source': 'Activity.ImageQueueInsert', 'stage': 'enqueue', 'scope': 'host_queue'}


@dataclass(frozen=True)
class Cursor:
    commit_offset: int = 0
    window_offset: int = 0
    next_seq: int = 0


def _check_cursor(cursor):
    if not isinstance(cursor, Cursor) or not all(type(v) is int and 0 <= v <= cap for v, cap in (
            (cursor.commit_offset, MAX_COMMITS_BYTES), (cursor.window_offset, MAX_WINDOWS_BYTES),
            (cursor.next_seq, MAX_WINDOWS))) or (cursor.next_seq == 0 and cursor != Cursor()) or (
            cursor.next_seq > 0 and not (cursor.commit_offset and cursor.window_offset)):
        raise ValueError('Invalid host enqueue cursor')


def _tick(value):
    if type(value) is not str or not value.isascii() or not value.isdecimal() or len(value) > 20 or int(value) >= 2**64:
        raise ValueError('Invalid host enqueue tick')
    return int(value)


def _validate_window(value, seq):
    if (type(value) is not dict or value.get('format') != 'perfcollectios-host-queue-window-v1'
            or type(value.get('point_seq')) is not int or value['point_seq'] != seq
            or value.get('stage') != 'enqueue' or value.get('scope') != 'host_queue'
            or value.get('source') != 'Activity.ImageQueueInsert'
            or type(value.get('emitter_pid')) is not int or not 0 < value['emitter_pid'] < 2**31
            or type(value.get('host_observed_perf_ns')) is not int or value['host_observed_perf_ns'] < 0):
        raise ValueError('Host enqueue window contract mismatch')
    begin, end = _tick(value['begin_tick']), _tick(value['end_tick'])
    ticks = value.get('native_enqueue_ticks')
    if type(ticks) is not list or not 1 <= len(ticks) <= MAX_QUEUE_EVENTS:
        raise ValueError('Missing bounded host enqueue evidence ticks')
    ticks = [_tick(tick) for tick in ticks]
    if (not begin <= ticks[0] <= ticks[-1] < end or any(a >= b for a, b in zip(ticks, ticks[1:]))
            or type(value.get('event_count')) is not int or value['event_count'] != len(ticks)
            or type(value.get('interval_count')) is not int or value['interval_count'] != len(ticks) - 1):
        raise ValueError('Host enqueue window evidence does not fit its bounds')
    metrics = value.get('metrics')
    if type(metrics) is not dict or set(metrics) != METRIC_UNITS.keys():
        raise ValueError('Invalid host enqueue metric keys')
    for name, unit in METRIC_UNITS.items():
        metric = metrics[name]
        if type(metric) is not dict or metric.get('unit') != unit:
            raise ValueError('Invalid host enqueue metric unit')
        number = metric.get('value')
        if number is None:
            if metric.get('availability') != 'unknown' or not metric.get('reason'):
                raise ValueError('Missing host enqueue metric without a reason')
        elif (type(number) not in (int, float) or not math.isfinite(number) or number < 0
                or metric.get('availability') != 'observed'):
            raise ValueError('Invalid host enqueue metric value')


def read_committed_windows(directory, cursor=Cursor(), *, max_windows=64, through=None):
    """Read a bounded batch of fsynced host windows and verify every commit reference."""
    _check_cursor(cursor)
    if type(max_windows) is not int or not 1 <= max_windows <= 64:
        raise ValueError('Invalid host enqueue batch limit')
    if through is not None:
        _check_cursor(through)
        if cursor.commit_offset > through.commit_offset:
            raise ValueError('Host enqueue cursor past terminal seal')
        if cursor == through:
            return cursor, []
    try:
        directory = _checked_directory(directory)
        (directory / COMMITS_FILE).lstat()
    except FileNotFoundError:
        if cursor == Cursor() and through is None:
            return cursor, []
        raise
    result = []
    with _regular_reader(directory / COMMITS_FILE, MAX_COMMITS_BYTES) as commits, \
            _regular_reader(directory / WINDOWS_FILE, MAX_WINDOWS_BYTES) as windows:
        commits.seek(0, 2)
        if cursor.commit_offset > commits.tell():
            raise ValueError('Host enqueue index shrank')
        commits.seek(cursor.commit_offset)
        for _ in range(max_windows):
            remaining = 1025 if through is None else through.commit_offset - commits.tell()
            if remaining == 0:
                break
            line = commits.readline(min(1025, remaining))
            if len(line) > 1024:
                raise ValueError('Host enqueue commit exceeds byte budget')
            if not line.endswith(b'\n'):
                break
            commit = _load(line)
            if type(commit) is not dict or type(commit.get('seq')) is not int or commit['seq'] != cursor.next_seq:
                raise ValueError('Host enqueue commit sequence')
            ref = commit['window_ref']
            if (type(ref) is not dict or ref.get('file') != WINDOWS_FILE or type(ref.get('offset')) is not int
                    or ref['offset'] != cursor.window_offset or type(ref.get('length')) is not int
                    or not 0 < ref['length'] <= MAX_RECORD_BYTES or ref['offset'] + ref['length'] > MAX_WINDOWS_BYTES):
                raise ValueError('Invalid host enqueue window reference')
            windows.seek(ref['offset'])
            data = windows.read(ref['length'])
            if len(data) != ref['length'] or not data.endswith(b'\n') or hashlib.sha256(data).hexdigest() != ref.get('sha256'):
                raise ValueError('Host enqueue window hash mismatch')
            value = _load(data)
            _validate_window(value, cursor.next_seq)
            cursor = Cursor(commits.tell(), cursor.window_offset + len(data), cursor.next_seq + 1)
            _check_cursor(cursor)
            if through is not None and (cursor.window_offset > through.window_offset or cursor.next_seq > through.next_seq):
                raise ValueError('Host enqueue window crosses the terminal seal')
            result.append(value)
    return cursor, result


def _file_seals(directory, cursor):
    seals = {}
    for name, committed, cap in ((WINDOWS_FILE, cursor.window_offset, MAX_WINDOWS_BYTES),
                                 (COMMITS_FILE, cursor.commit_offset, MAX_COMMITS_BYTES)):
        full, prefix = hashlib.sha256(), hashlib.sha256()
        length = 0
        with _regular_reader(directory / name, cap) as stream:
            while block := stream.read(64 * 1024):
                full.update(block)
                prefix.update(block[:max(0, committed - length)])
                length += len(block)
                if length > cap:
                    raise ValueError('Host enqueue file exceeded its cap')
        if length < committed:
            raise ValueError('Host enqueue committed prefix is missing')
        seals[name] = {'file_bytes': length, 'file_sha256': full.hexdigest(),
                       'committed_bytes': committed, 'committed_sha256': prefix.hexdigest()}
    return seals


def verify_seal(directory):
    """Verify the terminal report, including physical and committed file prefixes."""
    try:
        directory = _checked_directory(directory)
        with _regular_reader(directory / REPORT_FILE, 8192) as stream:
            report = _load(stream.read(8193))
    except FileNotFoundError:
        return None
    if (report.get('format') != 'perfcollectios-host-enqueue-sidecar-v1'
            or report.get('status') not in ('complete', 'no_queue_windows', 'failed')):
        raise ValueError('Invalid host enqueue report')
    limit = Cursor(**report['committed_prefix'])
    _check_cursor(limit)
    if ((report['status'] == 'complete' and limit.next_seq == 0)
            or (report['status'] == 'no_queue_windows' and limit.next_seq != 0)):
        raise ValueError('Host enqueue status contradicts its seal')
    seals = _file_seals(directory, limit)
    if seals != report.get('files') or (report['status'] != 'failed' and any(
            f['file_bytes'] != f['committed_bytes'] for f in seals.values())):
        raise ValueError('Host enqueue seal mismatch')
    cursor = Cursor()
    while cursor != limit:
        cursor, windows = read_committed_windows(directory, cursor, through=limit)
        if not windows or any(w.get('emitter_pid') != report['emitter_pid'] or
                              w.get('emitter_instance_sha256') != report['emitter_instance_sha256']
                              or w.get('run_id') != report['run_id'] for w in windows):
            raise ValueError('Host enqueue sealed identity or prefix mismatch')
    return report, limit


class HostEnqueueSource:
    def __init__(self, directory, pid, instance, *, run_id, synthetic=False):
        self.directory = Path(directory)
        self.directory.mkdir(exist_ok=False)
        self.pid = pid
        self.run_id = run_id
        self.instance = hashlib.sha256(json.dumps(instance, sort_keys=True, allow_nan=False).encode()).hexdigest()
        self.synthetic = synthetic
        self.cursor = Cursor()
        self.mapping = None
        self.packet = None
        self.groups = {}
        self.counts = Counter()
        self.error = None
        self.error_lock = threading.Lock()
        self.pending = queue.Queue(MAX_PENDING_WINDOWS)
        self.stop_writer = threading.Event()
        self.windows = (self.directory / WINDOWS_FILE).open('xb')
        try:
            self.commits = (self.directory / COMMITS_FILE).open('xb')
        except BaseException:
            self.windows.close()
            raise
        self.writer = threading.Thread(target=self._write_windows, name='ios-host-enqueue', daemon=True)
        try:
            self.writer.start()
        except BaseException:
            self.windows.close()
            self.commits.close()
            raise

    def fail(self, error):
        with self.error_lock:
            self.error = self.error or type(error).__name__

    def mapping_notice(self, mapping, seq):
        for group in self.groups.values():
            if group['stream'] is not None:
                group['stream'].stop()
        self.groups.clear()
        if mapping and all(type(mapping.get(k)) is int and 0 < mapping[k] < 2**32 for k in ('numerator', 'denominator')):
            self.mapping = (seq, mapping['numerator'], mapping['denominator'])
        else:
            self.mapping = None

    def begin_packet(self, payload, entry):
        self.packet = (payload, entry['source_seq'], entry['observed_host_perf_ns'])
        self.packet_sha = None

    def end_packet(self):
        self.packet = None

    def accept(self, row):
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

        if self.error:
            raise RuntimeError('Host enqueue optional writer stopped')
        self.counts['selected_insert_rows'] += 1
        data = dict(zip(row['columns'], row['values']))
        name = text(data.get('name'))
        if name != 'ImageQueueInsert' or pid_of(data.get('process')) != self.pid:
            raise ValueError('Native host enqueue selection mismatch')
        scope, identifier, tick = (data.get(k) for k in ('scope', 'identifier', 'time'))
        if not (type(scope) is bytes and 0 < len(scope) <= 16 and type(identifier) is bytes and
                0 < len(identifier) <= 16 and type(tick) is bytes and len(tick) == 8):
            self.counts['unsupported_identity_rows'] += 1
            self._break_open_windows()
            return
        if self.mapping is None:
            self.counts['missing_time_mapping_rows'] += 1
            return
        scope, identifier, tick = scope.hex(), identifier.hex(), int.from_bytes(tick, 'little')
        values, status = fields((text(data.get('subsystem')), text(data.get('category')), name),
                                text(data.get('format-string')), decode_message_arguments(data.get('message')))
        key = (scope, identifier)
        if status != 'exact_profile_fields':
            self.counts['unsupported_format_rows'] += 1
            self._break_open_windows(key)
            return
        if key not in self.groups:
            if len(self.groups) >= MAX_QUEUES:
                self.counts['queue_limit_rows'] += 1
                return
            self.groups[key] = {'stream': None, 'run': 0, 'last_tick': None, 'ordinal': 0}
        group = self.groups[key]
        epoch, numerator, denominator = self.mapping
        width = (1_000_000_000 * denominator + numerator - 1) // numerator
        generation = values['sampleGeneration']['value']
        fingerprint = tuple(v['value'] for v in values.values())
        last_tick = group['last_tick']
        if last_tick is not None:
            if tick == last_tick and group['fingerprint'] == fingerprint:
                self.counts['duplicate_rows'] += 1
                return
            if tick <= last_tick or tick - last_tick > 2 * width or generation - group['generation'] not in (0, 1):
                self._break_open_windows(key)
            if tick <= last_tick:
                self.counts['out_of_order_rows'] += 1
                return
        if tick + width >= 2**64:
            self.counts['unsupported_clock_rows'] += 1
            return
        if group['stream'] is None:
            identity = FrameScope('Activity.ImageQueueInsert', self.instance, scope + ':' + identifier,
                                  group['run'], 'activity.device.mach_continuous', epoch, numerator, denominator)
            group['stream'] = EnqueueWindowStream(identity, tick, width, self.pid, scope, identifier,
                                                   retain_ticks=True, max_frames=MAX_QUEUE_EVENTS)
        payload, seq, observed = self.packet
        if self.packet_sha is None:
            self.packet_sha = hashlib.sha256(payload).hexdigest()
        ref = f"{seq}:{row['native_row_in_payload']}:{self.packet_sha}"
        for window in group['stream'].offer(tick, group['ordinal'], generation, ref):
            self.pending.put_nowait((window, observed))
        group.update(last_tick=tick, generation=generation, fingerprint=fingerprint, ordinal=group['ordinal'] + 1)

    def _break_open_windows(self, key=None):
        groups = self.groups.values() if key is None else (self.groups[key],) if key in self.groups else ()
        for group in groups:
            if group['stream'] is not None:
                group['stream'].stop()
                group.update(stream=None, run=group['run'] + 1, ordinal=0)

    def _append(self, window, observed):
        if self.cursor.next_seq >= MAX_WINDOWS:
            raise OverflowError('Host enqueue window budget')
        window.update(point_seq=self.cursor.next_seq, host_observed_perf_ns=observed,
                      run_id=self.run_id, provenance='synthetic_fixture' if self.synthetic else 'device_capture')
        ref = _persist(self.windows, window, MAX_WINDOWS_BYTES)['reference']
        if ref['length'] > MAX_RECORD_BYTES:
            raise OverflowError('Host enqueue record byte budget')
        _persist(self.commits, {'seq': self.cursor.next_seq, 'window_ref': ref}, MAX_COMMITS_BYTES)
        self.cursor = Cursor(self.commits.tell(), self.windows.tell(), self.cursor.next_seq + 1)

    def _write_windows(self):
        try:
            while True:
                try:
                    item = self.pending.get(timeout=.05)
                except queue.Empty:
                    if self.stop_writer.is_set():
                        break
                    continue
                self._append(*item)
        except Exception as exc:
            self.fail(exc)
        finally:
            for stream in (self.windows, self.commits):
                try:
                    stream.close()
                except Exception as exc:
                    self.fail(exc)

    def finish(self, *, omitted=0, primary_complete=True):
        self._break_open_windows()
        self.stop_writer.set()
        self.writer.join(WRITER_STOP_S)
        if self.writer.is_alive():
            return {**descriptor('unsealed'), 'error': 'host_enqueue_writer_unsettled'}
        if omitted and self.error is None:
            self.error = 'native_enqueue_row_budget'
        if not primary_complete and self.error is None:
            self.error = 'activity_capture_incomplete'
        status = 'failed' if self.error else 'complete' if self.cursor.next_seq else 'no_queue_windows'
        report = {'format': 'perfcollectios-host-enqueue-sidecar-v1', 'status': status, 'error': self.error,
                  'emitter_pid': self.pid, 'emitter_instance_sha256': self.instance, 'run_id': self.run_id,
                  'counts': dict(self.counts),
                  'native_omitted_rows': omitted, 'committed_prefix': asdict(self.cursor),
                  'files': _file_seals(self.directory, self.cursor)}
        tmp = self.directory / (REPORT_FILE + '.tmp')
        with tmp.open('xb') as output:
            _persist(output, report, 8192)
        tmp.replace(self.directory / REPORT_FILE)
        return {**descriptor(status), 'windows': self.cursor.next_seq, 'emitter_pid': self.pid,
                'error': self.error}
