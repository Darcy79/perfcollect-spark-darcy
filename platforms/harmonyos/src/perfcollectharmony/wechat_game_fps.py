"""One-shot delivery of early-bounded RenderService window rates to resource points."""
from __future__ import annotations

from collections import deque
import threading
import time

from .render_surface import observe_wagame_surface, read_wagame_surface_timestamps

WECHAT_PACKAGE = 'com.tencent.wechat'
_PERIOD_S = 1.0
_MAX_WINDOW_NS = 8_000_000_000
_MAX_AGE_NS = 2_000_000_000
_PENDING_CAPACITY = 8
_RECHECK_GAP_CAPACITY = 16
_TIMING_CAPACITY = 8
_RETAINED_GAP_REASONS = ('no_game_surface', 'surface_query_failed', 'timing_query_failed')
_RECHECK_REASONS = ('no_game_surface', 'no_new_records')
_RECHECK_OUTCOMES = ('recovered', 'failed', 'timed_out', 'cancelled', 'cancelled_before_query',
                     'skipped_no_baseline', 'skipped_backoff', 'skipped_budget', 'skipped_direct_limit')
_MAX_DIRECT_RECHECKS = 3
_RECHECK_WAIT_S = 0.08
_RECHECK_MIN_QUERY_S = 0.15
_RECHECK_MAX_QUERY_S = 0.45
_RECHECK_INTERVAL_S = 2
_RECHECK_MAX_BACKOFF_S = 16
_MAX_TERMINAL_RECORDS_PER_WINDOW = 512
_TIMESTAMP_LIMIT = (1 << 63) - 1


def _layer_identity(read):
    layer = read['layer']
    return layer['name'], layer['node_id'], layer['layer_id'], read.get('buffer_queue_id')


def _contradicts_layer(previous, read):
    if previous is None or not read.get('layer'):
        return False
    identity = _layer_identity(read)
    expected = previous[0]
    return identity[:3] != expected[:3] or (identity[3] is not None and identity[3] != expected[3])


def _zero_unverified_reason(identity, previous_read, current):
    if not identity[-1]:
        return 'queue_unverified'
    if previous_read is None:
        return 'adjacent_full_read_missing'
    before, after = previous_read.get('frame_records'), current.get('frame_records')
    if not before or not after:
        return 'raw_ring_unavailable'
    if previous_read.get('frame_records_complete') is not True or current.get('frame_records_complete') is not True:
        return 'raw_ring_incomplete'
    if before != after:
        return 'raw_ring_changed'
    if (any(not 0 < column < _TIMESTAMP_LIMIT for pair in after for column in pair)
            or any(a[0] < b[0] or a[1] < b[1] for a, b in zip(after, after[1:]))):
        return 'raw_ring_invalid'
    return None


def _window(previous, current, *, previous_read=None):
    """Count only a new leading run followed by the surviving prefix of the prior buffer."""
    if current['status'] != 'observed':
        return None, (current['status'], None, None, None)
    identity = _layer_identity(current)
    stamp = current['read_host_monotonic_ns']
    pairs = tuple(tuple(pair) for pair in current['timestamp_pairs']
                  if all(0 < column < _TIMESTAMP_LIMIT for column in pair))
    if type(stamp) is not int or not pairs:
        return None, ('no_valid_records', None, None, None)
    baseline = identity, stamp, pairs
    if previous is None or previous[0] != identity:
        return baseline, ('first_window' if previous is None else 'layer_changed', stamp, None, None)
    _, before_stamp, before = previous
    elapsed = stamp - before_stamp
    if not 0 < elapsed <= _MAX_WINDOW_NS:
        return baseline, ('invalid_window_length', stamp, None, None)
    known = set(before)
    first_shared = next((i for i, pair in enumerate(pairs) if pair in known), None)
    if first_shared is None:
        return baseline, ('no_buffer_overlap', stamp, None, None)
    remaining = pairs[first_shared:]
    if remaining != before[:len(remaining)]:
        return baseline, ('buffer_discontinuity', stamp, None, None)
    if not first_shared:
        if _zero_unverified_reason(identity, previous_read, current) is None:
            return baseline, (None, stamp, elapsed, 0)
        return baseline, ('no_new_records', stamp, None, None)
    return baseline, (None, stamp, elapsed, first_shared)


def _present_overlap(before, after):
    """Match the actual ordered ring records, including any sentinel padding."""
    if not before or not after:
        return None
    matches = [index for index, row in enumerate(after) if row == before[0]]
    if len(matches) != 1 or not matches[0]:
        return None
    cut = matches[0]
    if after[cut:] != before[:len(after) - cut]:
        return None
    recent = after[:cut + 1]
    if any(not all(0 < column < _TIMESTAMP_LIMIT for column in row) for row in recent):
        return None

    previous_present = recent[-1][1]
    intervals = []
    for _, present in reversed(recent[:-1]):
        delta = present - previous_present
        if delta < 0:
            return None
        if delta > 0:
            intervals.append(delta)
        previous_present = present
    if not intervals:
        return None
    return recent, intervals, previous_present


def _present_intervals(previous, current, view):
    if previous is None or view[0] is not None or view[3] == 0:
        return None
    queue = current.get('buffer_queue_id')
    if queue is None or queue != previous.get('buffer_queue_id'):
        return None
    overlap = _present_overlap(previous.get('frame_records'), current.get('frame_records'))
    if overlap is None:
        return None
    recent, intervals, previous_present = overlap
    _, read_ns, window_ns, _ = view
    return {
        'intervals': intervals, 'source': 'RenderService.wagame_buffer.presentTime',
        'scope': 'game_render_layer',
        'source_timestamp': {'value': previous_present, 'unit': 'ns', 'clock_domain': 'RenderService_present'},
        'window_end_host_monotonic_ns': read_ns, 'window_duration_ns': window_ns,
        'present_records_newest_first': recent if len(recent) <= _MAX_TERMINAL_RECORDS_PER_WINDOW else None,
    }


def _timestamp_overlap_window(previous_stamp, previous_read, current):
    if current['status'] != 'observed':
        return (current['status'], None, None, None)
    stamp = current.get('read_host_monotonic_ns')
    if type(stamp) is not int or not 0 < stamp - previous_stamp <= _MAX_WINDOW_NS:
        return ('invalid_window_length', None, None, None)
    before = previous_read.get('frame_records')
    after = current.get('frame_records')
    if not before or not after:
        return ('recheck_continuity_unverified', stamp, None, None)
    if before and after and after == before[:len(after)]:
        return ('no_new_records', stamp, None, None)
    overlap = _present_overlap(before, after)
    if overlap is not None:
        recent, _, _ = overlap
        new_records = set(recent[:-1])
        if (before.count(before[0]) == 1 and len(new_records) == len(recent) - 1 and new_records.isdisjoint(before)
                and all(a[0] >= b[0] for a, b in zip(recent, recent[1:]))):
            return (None, stamp, stamp - previous_stamp, len(new_records))
    return ('recheck_continuity_unverified', stamp, None, None)


def _fps_metric(reason, stamp, elapsed, count):
    metric = {
        'key': 'fps', 'display_name': '游戏图层观测 FPS', 'unit': 'fps',
        'value': count * 1e9 / elapsed if count is not None else None,
        'scope': 'game_render_layer', 'source': 'RenderService.wagame_buffer',
        'source_version': 'unknown', 'semantic_status': 'experimental',
        'statistic': 'new_records_per_host_second',
        'view': {'version': 1, 'label': '游戏图层观测 FPS', 'group': '帧率', 'color': '#4fc3f7', 'summary': []},
        'window': {'value': None, 'unit': 's', 'reason': 'variable_host_monotonic_read_window'},
        'quality': {'status': 'observed' if reason is None else 'missing', 'reason': reason},
        'reason': reason, 'reason_code': reason, 'observed_host_monotonic_ns': stamp,
    }
    if elapsed is not None:
        metric['aggregation'] = {'weight': elapsed / 1e9}
        metric['native_window'] = {'duration_ns': elapsed, 'end_host_monotonic_ns': stamp,
                                        'new_records': count}
    return metric


def _read_evidence(read, view):
    enumeration = read.get('enumeration', {})
    reason = view[0]
    return {'status': read['status'], 'window_reason': reason,
            'empty_output': enumeration.get('empty_output'), 'game_headers': enumeration.get('game_headers'),
            'parsed_game_layers': enumeration.get('parsed_game_layers'),
            'visible_game_layers': enumeration.get('visible_game_layers'),
            'unknown_visibility_layers': enumeration.get('unknown_visibility_layers'),
            'queue_reported': bool(read.get('buffer_queue_id')),
            'timestamp_records': len(read.get('timestamp_pairs', ())),
            'zero_unverified_reason': read.get('zero_unverified_reason'),
            'advanced': bool(view[3]) if reason is None else False if reason == 'no_new_records' else None}


def _keep_slowest(records, timing, score):
    if score <= 0 or (len(records) == _TIMING_CAPACITY and score <= records[-1][0]):
        return
    records.append((score, timing))
    records.sort(key=lambda item: item[0], reverse=True)
    del records[_TIMING_CAPACITY:]


class WechatGameFps:
    """At most one worker and a bounded FIFO of completed observations."""

    def __init__(self, client, key, recording_stop, user_stop):
        self.client = client
        self.key = key
        self.recording_stop = recording_stop
        self.user_stop = user_stop
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.pending = deque(maxlen=_PENDING_CAPACITY)
        self.produced = self.delivered = self.overwritten = self.expired = 0
        self.frame_gap = False
        self.frame_windows_suppressed = 0
        self.recheck_counts = {reason: dict.fromkeys(_RECHECK_OUTCOMES, 0) for reason in _RECHECK_REASONS}
        self.recheck_gaps = deque(maxlen=_RECHECK_GAP_CAPACITY)
        self.recheck_gaps_dropped = 0
        self.slowest_work = []
        self.slowest_successful_work = []
        self.longest_intervals = []
        self.next_recheck = 0.0
        self.recheck_backoff = _RECHECK_INTERVAL_S
        self.thread = None

    def is_set(self):
        return (self.closed.is_set() or self.recording_stop.is_set()
                or (self.user_stop is not None and self.user_stop.is_set()))

    def _record_gap(self, read, view, outcome, retry_evidence=None):
        with self.lock:
            if outcome in _RECHECK_OUTCOMES:
                self.recheck_counts[view[0]][outcome] += 1
            if len(self.recheck_gaps) == self.recheck_gaps.maxlen:
                self.recheck_gaps_dropped += 1
            self.recheck_gaps.append({'host_monotonic_ns': time.monotonic_ns(), 'outcome': outcome,
                                      'initial': _read_evidence(read, view), 'recheck': retry_evidence})

    def _wait_recheck(self):
        until = time.monotonic() + _RECHECK_WAIT_S
        while not self.is_set() and (remaining := until - time.monotonic()) > 0:
            self.closed.wait(min(remaining, 0.02))
        return not self.is_set()

    def _observe(self, timings, phase, *, deadline_s=None, previous_name=None):
        started_ns = time.monotonic_ns()
        options = {'stop_event': self}
        if deadline_s is not None:
            options['deadline_s'] = deadline_s
        try:
            if previous_name is None:
                read = observe_wagame_surface(self.client, self.key, **options)
            else:
                read = read_wagame_surface_timestamps(self.client, self.key, previous_name, **options)
        except (OSError, ValueError):
            read = {'status': 'render_query_failed'}
        commands = read.get('command_durations_ns', {})
        timings[phase] = {'status': read['status'], 'duration_ns': time.monotonic_ns() - started_ns,
                          'enumeration_ns': commands.get('enumeration'), 'timestamps_ns': commands.get('timestamps')}
        return read

    def _recheck(self, previous, previous_read, read, baseline, view, round_deadline, timings, *,
                 direct_attempts, allow_zero):
        now = time.monotonic()
        if previous is None or not previous[0][-1]:
            outcome = 'skipped_no_baseline'
        elif view[0] == 'no_game_surface' and (not previous_read.get('frame_records')
                                               or time.monotonic_ns() - previous[1] >= _MAX_WINDOW_NS):
            outcome = 'skipped_no_baseline'
        elif view[0] == 'no_game_surface' and direct_attempts >= _MAX_DIRECT_RECHECKS:
            outcome = 'skipped_direct_limit'
        elif now < self.next_recheck:
            outcome = 'skipped_backoff'
        elif round_deadline - now < _RECHECK_WAIT_S + _RECHECK_MIN_QUERY_S:
            outcome = 'skipped_budget'
        else:
            wait_started_ns = time.monotonic_ns()
            ready = self._wait_recheck()
            timings['recheck_wait_ns'] = time.monotonic_ns() - wait_started_ns
            if ready:
                return self._read_recheck(previous, previous_read, read, baseline, view, round_deadline, timings,
                                          allow_zero=allow_zero)
            outcome = 'cancelled_before_query'
        self._record_gap(read, view, outcome)
        return read, baseline, view, False

    def _read_recheck(self, previous, previous_read, read, baseline, view, round_deadline, timings, *, allow_zero):
        now = time.monotonic()
        if round_deadline - now < _RECHECK_MIN_QUERY_S:
            self._record_gap(read, view, 'skipped_budget')
            return read, baseline, view, False
        deadline = min(round_deadline, now + _RECHECK_MAX_QUERY_S)
        direct = view[0] == 'no_game_surface'
        if direct:
            remaining = (_MAX_WINDOW_NS - (time.monotonic_ns() - previous[1])) / 1e9
            if remaining < _RECHECK_MIN_QUERY_S:
                self._record_gap(read, view, 'skipped_budget')
                return read, baseline, view, False
            deadline = min(deadline, now + remaining)
            retry = self._observe(timings, 'recheck', deadline_s=deadline, previous_name=previous[0][0])
            rebaseline, revised = None, _timestamp_overlap_window(
                previous_read['read_host_monotonic_ns'], previous_read, retry)
        else:
            retry = self._observe(timings, 'recheck', deadline_s=deadline)
            before, initial = previous_read.get('frame_records'), read.get('frame_records')
            zero_candidate = (allow_zero and initial and before and
                              (initial == before or (read.get('frame_records_complete') is not True
                                                     and initial == before[:len(initial)])))
            rebaseline, revised = _window(previous, retry, previous_read=previous_read if zero_candidate else None)
            if revised[3] == 0 and revised[1] <= baseline[1]:
                revised = ('recheck_continuity_unverified', revised[1], None, None)
        finished = time.monotonic()
        evidence = _read_evidence(retry, revised)
        if self.is_set():
            self._record_gap(read, view, 'cancelled', evidence)
            return read, baseline, view, False
        if finished >= deadline or retry['status'] == 'recheck_deadline_elapsed':
            outcome = 'timed_out'
        elif revised[0] is None and (direct or revised[3] == 0
                                    or _present_intervals(previous_read, retry, revised) is not None):
            outcome = 'recovered'
        else:
            outcome = 'failed'
            if revised[0] is None:
                revised = ('recheck_continuity_unverified', revised[1], None, None)
                evidence['advanced'] = None
                evidence['window_reason'] = revised[0]
        if outcome == 'recovered':
            self.recheck_backoff = _RECHECK_INTERVAL_S
        else:
            self.recheck_backoff = min(self.recheck_backoff * 2, _RECHECK_MAX_BACKOFF_S)
        self.next_recheck = finished if direct and outcome == 'recovered' else finished + self.recheck_backoff
        self._record_gap(read, view, outcome, evidence)
        if outcome == 'timed_out':
            if _contradicts_layer(previous, retry):
                return retry, None, view, False
            return read, baseline, view, False
        if direct and outcome != 'recovered':
            return read, baseline, view, False
        return retry, rebaseline, revised, outcome == 'recovered'

    def _run(self):
        previous = previous_read = None
        frame_contiguous = False
        retained_after_missing = False
        direct_cursor = None
        direct_attempts = 0
        last_start_ns = last_read_ns = last_wait_ns = last_work_ns = None
        while not self.is_set():
            start = time.monotonic()
            start_ns = time.monotonic_ns()
            timings = {'round_start_ns': start_ns, 'round_start_interval_ns': None if last_start_ns is None
                       else start_ns - last_start_ns, 'previous_loop_wait_ns': last_wait_ns,
                       'previous_work_ns': last_work_ns,
                       'read_interval_ns': None, 'recheck': None, 'recheck_wait_ns': None}
            observed = self._observe(timings, 'initial')
            if self.is_set():
                return
            if retained_after_missing and time.monotonic_ns() - previous[1] > _MAX_WINDOW_NS:
                previous = previous_read = None
                retained_after_missing = False
            baseline, view = _window(previous, observed,
                                     previous_read=None if retained_after_missing else previous_read)
            recovered = False
            if direct_cursor is not None and time.monotonic_ns() - direct_cursor[0][1] >= _MAX_WINDOW_NS:
                direct_cursor = None
            reconfirming = direct_cursor is not None and baseline is not None
            if direct_cursor is not None:
                verified, direct_read = direct_cursor
                # The cursor carries no new identity and inherits the original verification's expiry.
                if reconfirming:
                    direct_cursor = None
                    if baseline[0] == verified[0]:
                        view = _timestamp_overlap_window(direct_read['read_host_monotonic_ns'], direct_read, observed)
                    else:
                        view = ('layer_changed', baseline[1], None, None)
                elif view[0] not in _RETAINED_GAP_REASONS or _contradicts_layer(verified, observed):
                    direct_cursor = None
            if view[0] == 'no_new_records':
                observed['zero_unverified_reason'] = ('previous_read_name_only' if reconfirming else
                    _zero_unverified_reason(baseline[0], None if retained_after_missing else previous_read, observed))
            if view[0] in _RECHECK_REASONS and not reconfirming:
                direct = view[0] == 'no_game_surface'
                anchor, anchor_read = direct_cursor if direct and direct_cursor is not None else (previous, previous_read)
                observed, baseline, view, recovered = self._recheck(
                    anchor, anchor_read, observed, baseline, view, start + _PERIOD_S, timings,
                    direct_attempts=direct_attempts, allow_zero=not retained_after_missing)
                if direct and timings['recheck'] is not None:
                    direct_attempts += 1
                if direct and recovered:
                    direct_cursor = (anchor, observed)
            elif view[0] not in (None, 'first_window'):
                self._record_gap(observed, view, 'not_eligible')
            if retained_after_missing and view[0] is None and not recovered:
                if _present_intervals(previous_read, observed, view) is None:
                    view = ('gap_continuity_unverified', view[1], None, None)
                    self._record_gap(observed, view, 'not_eligible')
            # Recovery establishes a new baseline for subsequent frame intervals.
            # The FPS rate uses the real read interval, with no frame-time point for the interruption.
            frame = (_present_intervals(previous_read, observed, view)
                     if frame_contiguous and not recovered and not reconfirming else None)
            if baseline is not None and baseline[0][-1]:
                direct_attempts = 0
            retained_after_missing = (view[0] in _RETAINED_GAP_REASONS and previous is not None
                                      and bool(previous[0][-1]) and bool(previous_read.get('frame_records'))
                                      and not _contradicts_layer(previous, observed))
            if not retained_after_missing:
                previous = baseline
                previous_read = observed if baseline is not None else None
            frame_contiguous = baseline is not None and view[3] != 0 and view[0] not in (
                'no_new_records', 'recheck_continuity_unverified', 'gap_continuity_unverified')
            with self.lock:
                active_witness_ns = time.monotonic_ns()
                if self.is_set():
                    return
                self._enqueue(view, frame, active_witness_ns=active_witness_ns)
            read_ns = baseline[1] if baseline is not None else view[1] if recovered else None
            if read_ns is not None:
                timings['read_interval_ns'] = None if last_read_ns is None else read_ns - last_read_ns
                last_read_ns = read_ns
            wait_s = max(0.0, _PERIOD_S - (time.monotonic() - start))
            wait_started_ns = time.monotonic_ns()
            closed = self.closed.wait(wait_s)
            last_wait_ns = time.monotonic_ns() - wait_started_ns
            last_start_ns = start_ns
            last_work_ns = wait_started_ns - start_ns
            timings.update(window_reason=view[0], fps_window_ns=view[2], work_ns=last_work_ns,
                           requested_loop_wait_ns=int(wait_s * 1e9), loop_wait_ns=last_wait_ns)
            with self.lock:
                _keep_slowest(self.slowest_work, timings, last_work_ns)
                if view[0] is None:
                    _keep_slowest(self.slowest_successful_work, timings, last_work_ns)
                _keep_slowest(self.longest_intervals, timings,
                              max(timings['round_start_interval_ns'] or 0, timings['read_interval_ns'] or 0))
            if closed:
                return

    def next_metric(self):
        if self.thread is None and not self.is_set():
            self.thread = threading.Thread(target=self._run, name='harmony-wagame-fps', daemon=True)
            self.thread.start()
        with self.lock:
            now = time.monotonic_ns()
            while self.pending:
                reason, stamp, elapsed, count, frame, _ = self.pending.popleft()
                if reason is None and not 0 <= now - stamp <= _MAX_AGE_NS:
                    self.expired += 1
                    self.frame_gap = True
                    continue
                self.delivered += 1
                metric = _fps_metric(reason, stamp, elapsed, count)
                if frame is not None:
                    if self.frame_gap:
                        self.frame_gap = False
                        self.frame_windows_suppressed += 1
                    else:
                        metric['frame_interval_observation'] = {key: value for key, value in frame.items()
                                                                if key != 'present_records_newest_first'}
                return metric
        return None

    def _enqueue(self, view, frame=None, *, active_witness_ns=None):
        reason, stamp, elapsed, count = view
        self.produced += 1
        if len(self.pending) == _PENDING_CAPACITY:
            self.overwritten += 1
            self.frame_gap = True
        completed = stamp if stamp is not None else (active_witness_ns or time.monotonic_ns())
        self.pending.append((reason, completed, elapsed, count, frame, active_witness_ns))

    def terminal_window_archive(self, stop_observed_host_monotonic_ns):
        """Preserve unread windows without delivering an invented resource point."""
        with self.lock:
            windows = []
            for reason, stamp, elapsed, count, frame, witness in self.pending:
                before_stop = (type(stamp) is int and type(witness) is int
                               and type(stop_observed_host_monotonic_ns) is int
                               and 0 <= stamp <= witness <= stop_observed_host_monotonic_ns)
                windows.append({
                    'disposition': 'before_stop_proven' if before_stop else 'stop_cutoff_unproven',
                    'read_host_monotonic_ns': stamp, 'active_witness_host_monotonic_ns': witness,
                    'duration_ns': elapsed, 'new_records': count, 'reason_code': reason,
                    'frame_observation': frame,
                })
        return {'policy': 'archive_only_no_resource_alignment', 'windows': windows,
                'stop_observed_host_monotonic_ns': stop_observed_host_monotonic_ns}

    def window_summary(self):
        with self.lock:
            return {'capacity': _PENDING_CAPACITY, 'produced': self.produced, 'delivered': self.delivered,
                    'overwritten': self.overwritten, 'expired': self.expired,
                    'unconsumed_at_stop': len(self.pending),
                    'frame_windows_suppressed': self.frame_windows_suppressed}

    def gap_recheck_summary(self):
        with self.lock:
            return {'counts': {reason: counts.copy() for reason, counts in self.recheck_counts.items()},
                    'recent_gap_capacity': _RECHECK_GAP_CAPACITY, 'older_gaps_omitted': self.recheck_gaps_dropped,
                    'recent_gaps': list(self.recheck_gaps),
                    'window_timing': {'clock': 'host_monotonic_ns', 'capacity_per_list': _TIMING_CAPACITY,
                                      'slowest_work': [row for _, row in self.slowest_work],
                                      'slowest_successful_work': [row for _, row in self.slowest_successful_work],
                                      'longest_intervals': [row for _, row in self.longest_intervals]}}

    def close(self):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
