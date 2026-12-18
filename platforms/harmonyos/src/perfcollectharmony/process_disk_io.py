"""Asynchronous process storage rates from bracketed /proc/PID/io snapshots."""

from collections import deque
import re
import threading
import time

from .failures import classify_failure
from .hdc import (HdcError, PROCESS_DISK_CMDLINE_MAX_BYTES, PROCESS_DISK_PERIOD_S,
                  PROCESS_DISK_SEGMENT_WINDOWS, PROCESS_DISK_WINDOW_BYTES)


_MAX_WINDOW_NS = 6_000_000_000
_MAX_FRAME_ASSEMBLY_NS = PROCESS_DISK_PERIOD_S * 1_000_000_000 // 4
_MAX_WALL_ARRIVAL_DELTA_SKEW_NS = PROCESS_DISK_PERIOD_S * 1_000_000_000 // 4
_CAPACITY = 4
_WALL_REJECTION_CAPACITY = 16
_NAME_TOO_LONG = 'process_disk_expected_name_too_long'
_INVALID_NAME = 'process_disk_expected_name_invalid'
CPU_CAPACITY_KEY = 'cpu.process_percent_of_device_capacity'
_CPU_LABEL = '进程 CPU（占整机容量）'
_DIRECTIONS = {
    'read_bytes': ('io.process_disk_read_bytes_per_second', '进程磁盘读取速率', '#60a5fa'),
    'write_bytes': ('io.process_disk_write_bytes_per_second', '进程磁盘写入速率', '#c084fc'),
}
_DEVICE_CLOCK = 'device_proc_uptime'
_WALL_CLOCK = 'device_wall_epoch_ns'
_PROC_SOURCE = 'procfs'
_STORAGE_SOURCE = 'hidumper_storage'
_STORAGE_HEADER = re.compile(r'^\s*(?:[-=]+[ \t]*)?/proc/([0-9]{1,10})/io[ \t]*:?[ \t]*(?:[-=]+)?[ \t]*\r?$', re.M)
_STORAGE_LINE = re.compile(r'[ \t]*(?:rchar|wchar|syscr|syscw|read_bytes|write_bytes|cancelled_write_bytes):[^\r\n]*')
_WINDOW_END = re.compile(rb'\n__pc_window__\r?\n')
_SEGMENT_END = b'__pc_segment_end__'
_MIN_RETRY_S = 2
_MAX_RETRY_S = 16
_SEGMENT_TAIL_TIMEOUT = 'process_disk_segment_tail_timeout'
_USABLE_WINDOW_REASONS = {None, 'process_disk_first_window', 'process_cpu_capacity_first_window'}


def disk_metric(field, *, value=None, reason='process_disk_not_observed', elapsed_ns=None, raw=None,
                counter_source=None, clock_domain=None):
    key, label, color = _DIRECTIONS[field]
    return {'key': key, 'display_name': label, 'value': value, 'unit': 'bytes/s', 'scope': 'process', 'raw': raw,
            'source': f'/proc/<pid>/io:{field}', 'counter_source': counter_source,
            'source_version': 'unknown', 'reason_code': reason,
            'statistic': 'cumulative_counter_delta_per_second',
            'window': {'value': elapsed_ns / 1e9 if elapsed_ns is not None else None, 'unit': 's', 'reason': reason,
                       'counter_source': counter_source, 'clock_domain': clock_domain,
                       'clock_validation': ('host_monotonic_delta' if elapsed_ns is not None and clock_domain == _WALL_CLOCK
                                            else None)},
            'view': {'version': 1, 'label': label, 'group': '磁盘', 'color': color, 'summary': []}}


def disk_descriptions():
    return [disk_metric(field, reason='preflight_required') for field in _DIRECTIONS]


def cpu_capacity_metric(reason, *, value=None, raw=None, native_window=None):
    metric = {'key': CPU_CAPACITY_KEY, 'display_name': _CPU_LABEL, 'value': value,
              'unit': '%', 'scope': 'process', 'source': '/proc/<pid>/stat+/proc/stat:cpu',
              'source_version': 'procfs-tick-delta-v1', 'statistic': 'process_tick_delta_over_device_tick_delta',
              'reason_code': reason, 'raw': raw,
              'window': {'value': None, 'unit': 's', 'reason': 'paired_procfs_tick_deltas'},
              'view': {'version': 1, 'label': _CPU_LABEL, 'group': 'CPU 占用', 'color': '#ba68c8', 'summary': []}}
    if native_window is not None:
        metric['native_window'] = native_window
    return metric


def bound_start_ticks(binding, pid):
    if binding is None or binding.pid != pid:
        return None
    if type(binding.start_ticks) is int and binding.start_ticks > 0:
        return binding.start_ticks
    if isinstance(binding.token, str):
        match = re.fullmatch(r'[^:]+:([0-9]{1,10}):([0-9]{1,24})', binding.token)
        if match is not None and int(match[1]) == pid:
            return int(match[2]) or None
    return None


def _process_stat_fields(text, pid):
    match = re.fullmatch(r'([0-9]{1,10}) \(.*\) ([^\r\n]+)', text.strip())
    if match is None or int(match[1]) != pid:
        return None
    return match[2].split()


def process_start_ticks(text, pid):
    tail = _process_stat_fields(text, pid)
    if tail is None or len(tail) < 20 or not re.fullmatch(r'[0-9]{1,24}', tail[19]):
        return None
    return int(tail[19]) or None


def _parse_snapshot(text, pid, expected_argv0):
    sections = re.split(r'^__(pc_cmdline|pc_io|pc_clock|pc_cpu|pc_stat)__[ \t]*\r?$', text, flags=re.M)
    if len(sections) != 11 or sections[1::2] != ['pc_cmdline', 'pc_io', 'pc_clock', 'pc_cpu', 'pc_stat']:
        return None, {}, None, 'process_disk_invalid_snapshot', None
    before, cmdline, storage, clock_text, cpu_line, after = sections[::2]
    first, last = process_start_ticks(before, pid), process_start_ticks(after, pid)
    if first is None or last is None:
        return None, {}, None, 'target_instance_unverified', None
    if first != last:
        return None, {}, None, 'target_instance_changed', None
    try:
        if bytes.fromhex(cmdline) != expected_argv0:
            return None, {}, None, 'target_instance_changed', None
    except ValueError:
        return None, {}, None, 'target_instance_unverified', None

    values, reason, source = _parse_disk_counters(storage, pid)
    return first, values, _sample_clock(clock_text), reason, source, _parse_cpu_counters(after, pid, cpu_line)


def _parse_cpu_counters(stat, pid, aggregate):
    fields = _process_stat_fields(stat, pid)
    cpu = aggregate.split()
    if not fields or len(cpu) not in (9, 10, 11) or cpu[0] != 'cpu':
        return None
    # stat fields 14 and 15. The last two aggregate fields (guest) are already in user/nice.
    values = fields[11:13] + cpu[1:9]
    if not all(re.fullmatch(r'[0-9]{1,20}', value) and int(value) <= 2**64 - 1 for value in values):
        return None
    return tuple(map(int, values))


def _parse_disk_counters(storage, pid):
    source, _, counters = storage.strip().partition('\n')
    source = source.strip()
    if source == 'unavailable':
        reason = 'permission_denied' if counters.strip() == 'permission_denied' else 'process_disk_storage_source_unavailable'
        return {}, reason, None
    if source not in (_PROC_SOURCE, _STORAGE_SOURCE):
        return {}, 'process_disk_storage_source_unknown', None
    header_end = 0
    section_end = len(counters)
    if source == _STORAGE_SOURCE:
        headers = list(_STORAGE_HEADER.finditer(counters))
        if len(headers) != 1 or headers[0][1] != str(pid):
            return {}, 'process_disk_storage_target_unverified', source
        header_end = headers[0].end()
        section_end = header_end
        for line in counters[header_end:].splitlines(keepends=True):
            body = line.rstrip('\r\n')
            if body.strip() and not _STORAGE_LINE.fullmatch(body):
                break
            section_end += len(line)
    values = {}
    for field in _DIRECTIONS:
        matches = list(re.finditer(r'^[ \t]*' + field + r':[ \t]*([^\r\n]*)', counters, re.M))
        if len(matches) == 1 and header_end <= matches[0].start() < section_end:
            value = matches[0][1].strip()
            if re.fullmatch(r'[0-9]{1,20}', value) and int(value) <= 2**64 - 1:
                values[field] = int(value)
    if source == _STORAGE_SOURCE and len(values) != len(_DIRECTIONS):
        return {}, 'process_disk_storage_counters_unverified', source
    return values, None, source


def _sample_clock(text):
    kind, _, stamp_text = text.strip().partition('\n')
    kind, stamp_text = kind.strip(), stamp_text.strip()
    match = re.fullmatch(r'([0-9]{1,12})\.([0-9]{1,9})[ \t]+[0-9]{1,16}\.[0-9]{1,9}', stamp_text)
    if kind == 'uptime' and match is not None:
        stamp = int(match[1]) * 1_000_000_000 + int(match[2].ljust(9, '0'))
        return (stamp, _DEVICE_CLOCK)
    if kind == 'wall_ns' and re.fullmatch(r'[1-9][0-9]{18}', stamp_text):
        stamp = int(stamp_text)
        if stamp <= 2**63 - 1:
            return (stamp, _WALL_CLOCK)
    return None


def _source_timestamp(clock):
    return {'value': clock[0] if clock is not None else None, 'unit': 'ns',
            'clock_domain': clock[1] if clock is not None else None}


def _consistent_wall_delta(device_ns, host_ns):
    return (0 < device_ns <= _MAX_WINDOW_NS and 0 < host_ns <= _MAX_WINDOW_NS
            and abs(device_ns - host_ns) <= _MAX_WALL_ARRIVAL_DELTA_SKEW_NS)


class ProcessDiskIo:
    def __init__(self, client, key, pid, name, recording_stop, user_stop, *, start_ticks=None):
        self.client, self.key, self.pid, self.name = client, key, pid, name
        self.start_ticks = start_ticks
        self.recording_stop, self.user_stop = recording_stop, user_stop
        self.closed = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.pending = deque(maxlen=_CAPACITY)
        self.baselines = {}
        self.cpu_baseline = None
        self.produced = self.delivered = self.overwritten = self.expired = 0
        self.invalidated = self.cancelled_after_stop = 0
        self.sessions = self.completed_sessions = self.failed_sessions = self.cancelled_sessions = 0
        self.segment_tail_timeouts = 0
        self.windows = self.output_bytes = self.peak_chunk_bytes = self.peak_window_bytes = 0
        self.partial_windows_discarded = 0
        self.wall_rejections = deque(maxlen=_WALL_REJECTION_CAPACITY)
        self.wall_rejection_count = 0

    def is_set(self):
        return (self.closed.is_set() or self.recording_stop.is_set()
                or (self.user_stop is not None and self.user_stop.is_set()))

    def _observe_cpu_capacity(self, counters, clock, reason):
        previous = self.cpu_baseline
        self.cpu_baseline = None
        if reason is not None or counters is None or clock is None:
            return cpu_capacity_metric(reason or 'process_cpu_capacity_counters_unavailable')
        self.cpu_baseline = (counters, clock)
        raw = {'process_ticks': str(sum(counters[:2])), 'device_ticks': str(sum(counters[2:]))}
        if previous is None or previous[1][1] != clock[1]:
            return cpu_capacity_metric('process_cpu_capacity_first_window', raw=raw)
        elapsed = clock[0] - previous[1][0]
        if not 0 < elapsed <= _MAX_WINDOW_NS:
            return cpu_capacity_metric('process_cpu_capacity_window_discontinuity', raw=raw)
        deltas = tuple(current - before for current, before in zip(counters, previous[0]))
        if any(delta < 0 for delta in deltas):
            return cpu_capacity_metric('process_cpu_capacity_counter_reset', raw=raw)
        process_ticks, device_ticks = sum(deltas[:2]), sum(deltas[2:])
        if device_ticks <= 0 or process_ticks > device_ticks:
            return cpu_capacity_metric('process_cpu_capacity_delta_invalid', raw=raw)
        return cpu_capacity_metric(None, value=100 * process_ticks / device_ticks, raw=raw, native_window={
            'duration_ns': elapsed, 'clock_domain': clock[1],
            'process_delta_ticks': process_ticks, 'device_delta_ticks': device_ticks,
        })

    def _observation(self, ticks, values, clock, reason, counter_source=None, cpu_counters=None, *,
                     host_arrival_ns=None, chunk_arrival_ns=None):
        if ticks is not None:
            if self.start_ticks is not None and ticks != self.start_ticks:
                reason = 'target_instance_changed'
            else:
                self.start_ticks = ticks
        cpu_reason = reason if ticks is None or reason == 'target_instance_changed' else None
        cpu_clock = clock
        if cpu_clock is None and type(chunk_arrival_ns) is int and chunk_arrival_ns > 0:
            cpu_clock = (chunk_arrival_ns, 'host_perf_counter_ns')
        domain = clock[1] if clock is not None else None
        if reason is None:
            if domain is None:
                reason = 'process_disk_device_clock_unavailable'
            elif domain == _WALL_CLOCK and (type(host_arrival_ns) is not int or host_arrival_ns <= 0):
                reason = 'process_disk_wall_arrival_unverified'
        if reason is not None:
            self.baselines.clear()
        metrics = {CPU_CAPACITY_KEY: self._observe_cpu_capacity(cpu_counters, cpu_clock, cpu_reason)}
        rejected_pair = None
        for field, (key, _, _) in _DIRECTIONS.items():
            counter = values.get(field) if reason is None else None
            metric_reason = reason or 'process_disk_counter_unavailable'
            elapsed = rate = None
            if counter is None:
                self.baselines.pop(field, None)
            else:
                stamp = clock[0]
                previous = self.baselines.get(field)
                self.baselines[field] = (stamp, counter, domain, counter_source, host_arrival_ns)
                if previous is None:
                    metric_reason = 'process_disk_first_window'
                elif (domain, counter_source) != previous[2:4]:
                    metric_reason = 'process_disk_source_changed'
                elif counter < previous[1]:
                    metric_reason = 'process_disk_counter_reset'
                elif domain == _WALL_CLOCK and not _consistent_wall_delta(
                        stamp - previous[0], host_arrival_ns - previous[4]):
                    # The current independent observation can anchor the next adjacent pair.
                    rejected_pair = (stamp - previous[0], host_arrival_ns - previous[4])
                    metric_reason = 'process_disk_wall_delta_unverified'
                elif not 0 < stamp - previous[0] <= _MAX_WINDOW_NS:
                    metric_reason = 'process_disk_window_discontinuity'
                else:
                    elapsed = stamp - previous[0]
                    rate = (counter - previous[1]) * 1e9 / elapsed
                    metric_reason = None
            metrics[key] = disk_metric(field, value=rate, reason=metric_reason, elapsed_ns=elapsed,
                                       raw=str(counter) if counter is not None else None,
                                       counter_source=counter_source, clock_domain=domain)
        if rejected_pair is not None:
            device_delta, host_delta = rejected_pair
            with self.lock:
                self.wall_rejection_count += 1
                self.wall_rejections.append({'device_delta_ns': device_delta, 'host_delta_ns': host_delta,
                                             'deviation_ns': abs(device_delta - host_delta)})
        return metrics, clock, reason

    def _publish(self, metrics, clock, reason):
        with self.lock:
            if self.is_set():
                self.cancelled_after_stop += 1
                return
            self.produced += 1
            if reason == 'target_instance_changed':
                self.invalidated += len(self.pending)
                self.pending.clear()
            if len(self.pending) == _CAPACITY:
                self.overwritten += 1
            self.pending.append((metrics, clock, time.monotonic_ns()))

    def _segment(self, expected_argv0):
        buffer = bytearray()
        frames = received = 0
        frame_started_ns = None
        abort = None
        usable_segment = True
        measured_progress = False

        def on_chunk(stream, data, stamp):
            nonlocal frames, received, abort, frame_started_ns, usable_segment, measured_progress
            received += len(data)
            with self.lock:
                self.output_bytes += len(data)
                self.peak_chunk_bytes = max(self.peak_chunk_bytes, len(data))
            if stream != 'stdout':
                return True
            if not buffer:
                frame_started_ns = stamp
            buffer.extend(data)
            first_end = _WINDOW_END.search(buffer)
            coalesced = first_end is not None and _WINDOW_END.search(buffer, first_end.end()) is not None
            while match := _WINDOW_END.search(buffer):
                if match.end() > PROCESS_DISK_WINDOW_BYTES or frames >= PROCESS_DISK_SEGMENT_WINDOWS:
                    abort = 'output_budget_exceeded'
                    return False
                frame = bytes(buffer[:match.start()])
                del buffer[:match.end()]
                frames += 1
                # Arrival bounds corroborate wall-time deltas only when a window has its own timely read.
                isolated = not coalesced and not (buffer and frames < PROCESS_DISK_SEGMENT_WINDOWS)
                timely = (type(stamp) is int and type(frame_started_ns) is int
                          and 0 <= stamp - frame_started_ns <= _MAX_FRAME_ASSEMBLY_NS)
                host_arrival_ns = stamp if isolated and timely else None
                frame_started_ns = stamp if buffer else None
                with self.lock:
                    self.windows += 1
                    self.peak_window_bytes = max(self.peak_window_bytes, len(frame))
                if self.is_set():
                    with self.lock:
                        self.cancelled_after_stop += 1
                    return False
                try:
                    snapshot = _parse_snapshot(frame.decode('utf-8'), self.pid, expected_argv0)
                except UnicodeError:
                    snapshot = (None, {}, None, 'process_disk_invalid_snapshot', None)
                metrics, clock, reason = self._observation(
                    *snapshot, host_arrival_ns=host_arrival_ns, chunk_arrival_ns=stamp)
                usable_segment = usable_segment and all(
                    metric['reason_code'] in _USABLE_WINDOW_REASONS for metric in metrics.values())
                measured_progress = measured_progress or any(metric['value'] is not None for metric in metrics.values())
                self._publish(metrics, clock, reason)
                if reason == 'target_instance_changed':
                    abort = reason
                    return False
            if len(buffer) >= PROCESS_DISK_WINDOW_BYTES:
                abort = 'output_budget_exceeded'
                return False
            return True

        result = None
        failure = 'process_disk_query_failed'
        with self.lock:
            self.sessions += 1
        try:
            result = self.client.stream_process_disk_io(
                self.key, self.pid, cmdline_bytes=len(expected_argv0), on_chunk=on_chunk, stop_event=self)
        except (OSError, HdcError, RuntimeError, AttributeError, ValueError):
            pass
        tail = buffer.strip()
        if result is not None:
            if not result.ok:
                failure = classify_failure(result=result)['code']
                # A clean tail timeout still failed to acknowledge completion.
                # Keep the fast retry for segments with complete, usable measurements.
                if (abort is None and result.timed_out and not result.output_limited
                        and result.output_omission_reason in ('timeout', 'idle_timeout')
                        and result.local_process_reaped is True and not result.stderr.strip()
                        and not result.text_failure
                        and frames == PROCESS_DISK_SEGMENT_WINDOWS and tail in (b'', _SEGMENT_END)
                        and usable_segment and measured_progress):
                    failure = _SEGMENT_TAIL_TIMEOUT
            else:
                complete = frames == PROCESS_DISK_SEGMENT_WINDOWS and tail == _SEGMENT_END
                failure = None if complete else 'incomplete_transport'

        with self.lock:
            if tail and tail != _SEGMENT_END:
                self.partial_windows_discarded += 1
            if result is not None and result.observed_output_bytes is not None:
                self.output_bytes += max(0, result.observed_output_bytes - received)
            if self.is_set():
                self.cancelled_sessions += 1
            elif abort or failure:
                self.failed_sessions += 1
                if failure == _SEGMENT_TAIL_TIMEOUT:
                    self.segment_tail_timeouts += 1
            else:
                self.completed_sessions += 1
        return abort or failure

    def _run(self):
        try:
            expected_argv0 = self.name.encode('utf-8') + b'\0'
        except UnicodeError:
            expected_argv0 = b''
        if len(expected_argv0) > PROCESS_DISK_CMDLINE_MAX_BYTES:
            self._publish(*self._observation(None, {}, None, _NAME_TOO_LONG))
            return
        if len(expected_argv0) < 2 or b'\0' in expected_argv0[:-1]:
            self._publish(*self._observation(None, {}, None, _INVALID_NAME))
            return
        retry = _MIN_RETRY_S
        while not self.is_set():
            reason = self._segment(expected_argv0)
            if self.is_set() or reason == 'target_instance_changed':
                return
            if reason is None:
                retry = _MIN_RETRY_S
                continue
            self._publish(*self._observation(None, {}, None, reason))
            if reason == _SEGMENT_TAIL_TIMEOUT:
                retry = _MIN_RETRY_S
            if self.closed.wait(retry):
                return
            if reason != _SEGMENT_TAIL_TIMEOUT:
                retry = min(retry * 2, _MAX_RETRY_S)

    def next_observation(self):
        if self.thread is None and not self.is_set():
            self.thread = threading.Thread(target=self._run, name='harmony-process-disk', daemon=True)
            self.thread.start()
        with self.lock:
            now = time.monotonic_ns()
            while self.pending:
                metrics, clock, received_at = self.pending.popleft()
                if not 0 <= now - received_at <= _MAX_WINDOW_NS:
                    self.expired += 1
                    continue
                self.delivered += 1
                timing = {key: {'requested_interval_ms': PROCESS_DISK_PERIOD_S * 1000,
                                'source_timestamp': _source_timestamp(clock),
                                'observation': ('reported_value' if metric['value'] is not None
                                                else 'missing_no_interpolation')}
                          for key, metric in metrics.items()}
                return metrics, timing
        return None

    def close(self):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=2)

    def summary(self):
        with self.lock:
            return {'capacity': _CAPACITY, 'produced': self.produced, 'delivered': self.delivered,
                    'overwritten': self.overwritten, 'expired': self.expired,
                    'invalidated': self.invalidated, 'cancelled_after_stop': self.cancelled_after_stop,
                    'transport_sessions': self.sessions, 'completed_sessions': self.completed_sessions,
                    'failed_sessions': self.failed_sessions, 'cancelled_sessions': self.cancelled_sessions,
                    'segment_tail_timeouts': self.segment_tail_timeouts,
                    'inflight_at_terminal': self.sessions - self.completed_sessions - self.failed_sessions - self.cancelled_sessions,
                    'observed_windows': self.windows, 'observed_output_bytes': self.output_bytes,
                    'peak_chunk_bytes': self.peak_chunk_bytes, 'peak_window_bytes': self.peak_window_bytes,
                    'partial_windows_discarded': self.partial_windows_discarded,
                    'wall_delta_rejections': {
                        'arrival_clock_domain': 'host_perf_counter_ns',
                        'count': self.wall_rejection_count, 'capacity': self.wall_rejections.maxlen,
                        'older_omitted': self.wall_rejection_count - len(self.wall_rejections),
                        'recent': list(self.wall_rejections),
                    },
                    'unconsumed_at_stop': len(self.pending), 'worker_stopped': self.thread is None or not self.thread.is_alive(),
                    'terminal_only_windows': [
                        {'source_timestamp': _source_timestamp(clock), 'host_enqueued_monotonic_ns': host_ns, 'metrics': metrics}
                        for metrics, clock, host_ns in self.pending]}
