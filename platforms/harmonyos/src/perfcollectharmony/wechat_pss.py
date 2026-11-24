"""Explicit three-phase WeChat process PSS comparison for local diagnostics."""

import threading
import time

from .hdc import HdcError
from .hosted_target import host_process_snapshot
from .pid_probe import validate_pid_help
from .process_selection import available_instance
from .wechat_game_fps import WECHAT_PACKAGE

PHASES = ('before', 'during', 'after')
_MAX_CANDIDATES = 8
_PHASE_TIMEOUT_NS = 20_000_000_000
_STAT_TIMEOUT_S = 2


def _start_ticks(client, key, pid, stop):
    try:
        stat = client.wechat_process_stat(key, pid, stop_event=stop)
        return available_instance({'proc_stat': stat}, pid, time.monotonic_ns())['start_ticks']
    except (OSError, HdcError, ValueError):
        return None


def capture_phase(adapter, key, comparison_id, phase, help_response, *, record_raw, stop_event=None):
    """Capture after an explicit scene marker, using the existing one-shot N1 probe."""
    if phase not in PHASES or not comparison_id or not callable(record_raw):
        raise ValueError('explicit comparison, phase and raw evidence writer required')
    validate_pid_help(help_response)
    stop = stop_event if stop_event is not None else threading.Event()
    started = time.monotonic_ns()
    deadline = started + _PHASE_TIMEOUT_NS
    apps = adapter.recording_target_snapshot(key, stop)
    snapshot = host_process_snapshot(apps, WECHAT_PACKAGE)
    related = snapshot['related_processes']
    reason = None
    if snapshot['status'] != 'observed':
        reason = snapshot['reason']
    elif len({row['pid'] for row in related}) != len(related):
        reason = 'duplicate_candidate_pid'

    rows = []
    halt = reason
    for index, candidate in enumerate(related):
        pid, name = candidate['pid'], candidate['name']
        row = {'pid': pid, 'name': name, 'relationship': candidate['relationship'],
               'start_ticks': None, 'pss_kb': None, 'reason': None,
               'observed_host_monotonic_ns': None, 'source_timestamp_ms': None}
        rows.append(row)
        remaining = (deadline - time.monotonic_ns()) / 1e9
        row['reason'] = 'cancelled' if stop.is_set() else halt
        if row['reason'] is None and index >= _MAX_CANDIDATES:
            row['reason'] = 'candidate_limit_exceeded'
        if row['reason'] is None and remaining <= 2 * _STAT_TIMEOUT_S:
            row['reason'] = 'phase_budget_exhausted'
        if row['reason'] is not None:
            continue
        first = _start_ticks(adapter.client, key, pid, stop)
        remaining = (deadline - time.monotonic_ns()) / 1e9
        if stop.is_set() or first is None or remaining <= _STAT_TIMEOUT_S:
            row['reason'] = ('cancelled' if stop.is_set() else 'proc_identity_unavailable'
                             if first is None else 'phase_budget_exhausted')
            continue
        item = adapter.probe_process_snapshot(
            apps, WECHAT_PACKAGE, pid, name, help_response, connect_key=key,
            connection_generation=comparison_id, record_raw=record_raw, authorized=True,
            timeout_s=min(5, remaining - _STAT_TIMEOUT_S), stop_event=stop)
        row.update(observed_host_monotonic_ns=item['observed_host_monotonic_ns'],
                   source_timestamp_ms=item['source_timestamp_ms'])
        if not item['transport_complete'] or item['status'] == 'rejected':
            halt = 'previous_probe_remote_state_unknown'
            row['reason'] = item['reason'] or halt
            continue
        if stop.is_set() or deadline - time.monotonic_ns() < _STAT_TIMEOUT_S * 1e9:
            row['reason'] = 'cancelled' if stop.is_set() else 'phase_budget_exhausted'
            continue
        last = _start_ticks(adapter.client, key, pid, stop)
        if stop.is_set() or last != first:
            row['reason'] = ('cancelled' if stop.is_set() else 'proc_identity_unavailable'
                             if last is None else 'process_instance_changed')
            continue
        metric = item['metrics']['mem_pss_kb']
        row.update(start_ticks=first, pss_kb=metric['value'], reason=metric.get('reason_code'))

    status = ('cancelled' if stop.is_set() else 'partial'
              if reason or any(row['pss_kb'] is None for row in rows) else 'complete')
    return {'comparison_id': comparison_id, 'phase': phase, 'status': status, 'reason': reason,
            'started_host_monotonic_ns': started, 'completed_host_monotonic_ns': time.monotonic_ns(),
            'snapshot_host_monotonic_ns': snapshot['snapshot_received_host_monotonic_ns'],
            'identity_scope': 'same_diagnostic_run_pid_name_start_ticks', 'processes': rows}


def compare_phases(phases):
    """Make candidate observations from entry deltas; exit is retrospective only."""
    before, during, after = phases
    if tuple(item['phase'] for item in phases) != PHASES or len({item['comparison_id'] for item in phases}) != 1:
        raise ValueError('ordered phases from the same diagnostic run required')
    if any(left['completed_host_monotonic_ns'] > right['started_host_monotonic_ns']
           for left, right in zip(phases, phases[1:])):
        raise ValueError('diagnostic phase times must be ordered and non-overlapping')

    def delta(left, right):
        if left is None or right is None:
            return None, 'process_not_observed'
        if left['start_ticks'] is None or right['start_ticks'] is None:
            return None, 'proc_identity_unavailable'
        if (left['name'], left['start_ticks']) != (right['name'], right['start_ticks']):
            return None, 'process_instance_changed'
        if left['pss_kb'] is None or right['pss_kb'] is None:
            return None, 'pss_unavailable'
        return right['pss_kb'] - left['pss_kb'], None

    baselines = {row['pid']: row for row in before['processes']}
    exited = {row['pid']: row for row in after['processes']}
    comparisons = []
    for current in during['processes']:
        pid = current['pid']
        entry_change, entry_reason = delta(baselines.get(pid), current)
        exit_change, exit_reason = delta(current, exited.get(pid))
        comparisons.append({'pid': pid, 'name': current['name'], 'start_ticks': current['start_ticks'],
                            'during_minus_before_kb': entry_change, 'entry_reason': entry_reason,
                            'after_minus_during_kb': exit_change, 'exit_reason': exit_reason,
                            'exit_pss_decreased': None if exit_change is None else exit_change < 0})
    candidates = [row['pid'] for row in comparisons
                  if row['during_minus_before_kb'] is not None and row['during_minus_before_kb'] > 0]
    if len(candidates) > 1:
        reason = 'multiple_pss_increase_candidates'
    elif (before['status'] != 'complete' or during['status'] != 'complete'
          or any(row['entry_reason'] for row in comparisons)):
        reason = 'entry_comparison_incomplete'
    else:
        reason = 'positive_entry_pss_delta' if candidates else 'no_positive_entry_pss_delta'
    return {'format': 'harmony-wechat-pss-comparison-v1', 'status': 'candidate'
            if reason == 'positive_entry_pss_delta' else 'unattributed', 'reason': reason,
            'candidate_pids': candidates, 'mini_program_attribution': 'unattributed',
            'exit_evidence_usage': 'retrospective_only', 'comparisons': comparisons, 'phases': list(phases)}
