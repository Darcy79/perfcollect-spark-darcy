"""Bounded DevEco Testing log observation. No device access or sample publisher."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re

PREFIX = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[[^\]]+\] ([A-Z]+) \[([^\]]+)\] : (.*)$')
START = re.compile(r'^=====SMARTPERF OUTPUT (\d+) START===== lastTime (\d+)$')
END = re.compile(r'^=====SMARTPERF OUTPUT (\d+) END===== at (\d+)$')
FIELD = re.compile(r'^order:(\d+) ([A-Za-z_][A-Za-z_0-9]{0,127})=(.*)$')
CONVERTED = re.compile(r'^([-+]?\d+(?:\.\d+)?)\(([-+]?\d+(?:\.\d+)?)\)$')


class TestingStreamError(ValueError):
    pass


class TestingLogParser:
    def __init__(self, *, max_bytes=8*1024*1024, max_line_bytes=65536,
                 max_frame_bytes=262144, max_frames=2048):
        if any(type(v) is not int or v <= 0 for v in (max_bytes, max_line_bytes, max_frame_bytes, max_frames)):
            raise ValueError('positive finite stream budgets required')
        self.max_bytes, self.max_line_bytes = max_bytes, max_line_bytes
        self.max_frame_bytes, self.max_frames = max_frame_bytes, max_frames
        self.total = self.frames = 0; self.buffer = b''; self.current = None
        self.frame_bytes = 0; self.last_order = -1; self.previous_index = self.previous_stamp = None
        self.closed = False

    def feed(self, data):
        if self.closed: raise TestingStreamError('parser closed')
        if not isinstance(data, bytes): raise TypeError('bytes required')
        self.total += len(data)
        if self.total > self.max_bytes: raise TestingStreamError('total byte budget exceeded')
        self.buffer += data; lines = self.buffer.split(b'\n'); self.buffer = lines.pop()
        result = []
        for line in lines:
            frame = self._line(line)
            if frame is not None: result.append(frame)
        if len(self.buffer) > self.max_line_bytes: raise TestingStreamError('line byte budget exceeded')
        return result

    def _line(self, raw):
        if len(raw) > self.max_line_bytes: raise TestingStreamError('line byte budget exceeded')
        try: line = raw.decode('utf-8').rstrip('\r')
        except UnicodeDecodeError as exc: raise TestingStreamError('invalid UTF-8') from exc
        match = PREFIX.fullmatch(line)
        if match is None: raise TestingStreamError('unrecognized Testing log envelope')
        wall, level, tag, body = match.groups()
        start = START.fullmatch(body); end = END.fullmatch(body)
        if start:
            index, previous = map(int, start.groups())
            if self.current is not None: raise TestingStreamError('new START before matching END')
            if self.previous_index is not None and (index != self.previous_index + 1 or previous != self.previous_stamp):
                raise TestingStreamError('frame sequence/lastTime discontinuity; new session required')
            if self.frames >= self.max_frames: raise TestingStreamError('frame budget exceeded')
            self.current = {'frame_id': index, 'previous_source_time': previous, 'fields': {},
                'values': {}, 'line_levels': {}, 'log_wall_start': wall, 'status': 'provisional',
                'source': 'deveco_testing_transformed_log; not original SP stdout',
                'mini_program_attribution': 'unknown', 'production_sample_count': 0}
            self.frame_bytes = 0; self.last_order = -1
        if self.current is None: raise TestingStreamError('line outside a complete START/END frame')
        self.frame_bytes += len(raw) + 1
        if self.frame_bytes > self.max_frame_bytes: raise TestingStreamError('frame byte budget exceeded')
        if start: return None
        if end:
            index, stamp = map(int, end.groups())
            if index != self.current['frame_id'] or self.current['fields'].get('timestamp') != str(stamp):
                raise TestingStreamError('END ID or timestamp does not match frame')
            if stamp <= 0 or (self.previous_stamp is not None and stamp <= self.previous_stamp):
                raise TestingStreamError('source time not increasing')
            frame = self.current; frame.update({'source_timestamp_ms': stamp, 'log_wall_end': wall,
                                                'frame_boundary': 'matching_START_END_only'})
            frame['quality_observations'] = frame_quality(frame)
            self.frames += 1; self.previous_index = index; self.previous_stamp = stamp; self.current = None
            return frame
        field = FIELD.fullmatch(body)
        if field is None: raise TestingStreamError('unrecognized line inside Testing frame')
        order, key, value = field.groups()
        if int(order) <= self.last_order or key in self.current['fields']:
            raise TestingStreamError('duplicate or regressed field order/key')
        self.last_order = int(order)
        self.current['fields'][key] = value; converted = CONVERTED.fullmatch(value)
        self.current['values'][key] = {'logged_text': value,
            'reported_text': converted.group(1) if converted else value,
            'converted_text': converted.group(2) if converted else None,
            'conversion_unit': 'unverified', 'missing': value == ''}
        self.current['line_levels'][key] = level
        return None

    def close(self, *, require_complete=False):
        partial = self.current is not None or bool(self.buffer)
        self.closed = True; self.current = None; self.buffer = b''
        if require_complete and partial: raise TestingStreamError('incomplete frame/line at EOF')
        return {'completed_frames': self.frames, 'incomplete_tail': partial,
                'capture_completed': False, 'production_sample_count': 0}


def frame_identity(frame, expected_pid):
    if type(expected_pid) is not int or expected_pid <= 0: raise ValueError('explicit positive expected PID required')
    pid = frame['fields'].get('ProcId', '')
    reported = int(pid) if pid.isdecimal() and int(pid) > 0 else None
    status = 'unresolved' if reported is None else 'mismatch' if reported != expected_pid else 'pid_matches_name_unverified'
    return {'status': status, 'expected_pid': expected_pid, 'reported_pid': reported,
        'reported_name': frame['fields'].get('ProcAppName'), 'process_instance': 'unverified',
        'mini_program_attribution': 'unknown', 'production_sample_count': 0,
        'reason': 'PID/name/instance binding at sample time is not independently proved by this log'}


def frame_quality(frame):
    """Flag suspect reported values; never correct, exclude or certify units."""
    values = frame['values']
    try:
        pss = Decimal(values['pss']['reported_text']); total = Decimal(values['memTotal']['reported_text'])
    except (KeyError, InvalidOperation):
        return []
    if not pss.is_finite() or not total.is_finite() or total <= 0 or pss <= total:
        return []
    return [{'status': 'suspect', 'rule': 'reported_pss_exceeds_reported_total_memory',
        'comparability': 'conditional same-unit memory comparison; source units/semantics unverified',
        'logged_pss': values['pss']['logged_text'], 'logged_memTotal': values['memTotal']['logged_text'],
        'correction_applied': False, 'statistical_exclusion_applied': False,
        'policy': 'retain raw and timestamp; no divide-by-1000 repair or silent exclusion'}]


class TestingPreviewSession:
    """Caller-driven nonblocking step/deadline contract; no reader/thread owned.

    Caller must invoke step regularly and own transport cancellation. Deadlines
    checked here cannot interrupt a blocking read outside this class.
    """
    def __init__(self, expected_pid, *, raw_sink, on_frame, start_ns,
                 idle_timeout_ns=3000000000, wall_timeout_ns=30000000000, **budgets):
        frame_identity({'fields': {}}, expected_pid)
        if type(start_ns) is not int or start_ns < 0 or any(type(v) is not int or v <= 0 for v in (idle_timeout_ns, wall_timeout_ns)):
            raise ValueError('finite monotonic deadlines required')
        self.parser = TestingLogParser(**budgets); self.pid = expected_pid
        self.raw_sink, self.on_frame = raw_sink, on_frame
        self.start = self.last_data = self.last_call = start_ns
        self.idle = idle_timeout_ns; self.wall = wall_timeout_ns; self.outcome = None

    def step(self, data, *, now_ns, stop=False):
        if self.outcome is not None: raise TestingStreamError('preview session already ended')
        if type(now_ns) is not int or now_ns < self.last_call:
            self.outcome = {'status': 'failed', 'reason': 'host_clock_invalid', **self.parser.close()}
            raise TestingStreamError('host monotonic time regressed')
        self.last_call = now_ns
        reason = 'caller_stop' if stop else 'wall_timeout' if now_ns-self.start >= self.wall else 'idle_timeout' if now_ns-self.last_data >= self.idle else None
        if reason:
            self.outcome = {'status': 'cancelled' if stop else 'failed', 'reason': reason,
                            'unretained_input_bytes': len(data), **self.parser.close()}
            return deepcopy(self.outcome)
        try:
            if len(data) > self.parser.max_bytes - self.parser.total:
                self.outcome = {'status': 'failed', 'reason': 'output_budget_exceeded',
                    'unretained_input_bytes': len(data), **self.parser.close()}
                return deepcopy(self.outcome)
            if data:
                if self.raw_sink(data) is False:  # Preserve before any parse or callback.
                    raise TestingStreamError('raw sink rejected bytes')
                self.last_data = now_ns
            for frame in self.parser.feed(data):
                frame['identity_gate'] = frame_identity(frame, self.pid)
                if frame['identity_gate']['status'] != 'pid_matches_name_unverified':
                    self.outcome = {'status': 'failed', 'reason': 'target_' + frame['identity_gate']['status'],
                        'identity_gate': frame['identity_gate'], **self.parser.close()}
                    return deepcopy(self.outcome)
                if self.on_frame(frame) is False: raise TestingStreamError('preview callback rejected frame')
        except BaseException:
            self.outcome = {'status': 'failed', 'reason': 'parser_or_sink_failure', **self.parser.close()}
            raise
        return {'status': 'preview_only', 'completed_frames': self.parser.frames, 'production_sample_count': 0}
