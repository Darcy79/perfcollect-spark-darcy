"""Host-only target selection and caller-declared scene lifecycle.

No WeChat package/name heuristics, mini-program recognition or device queries.
Native metric scope stays unchanged. A scene annotation never proves ownership.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
import hashlib
import json
import threading
import time

from .core import CaptureResult
from .hdc import CommandResult
from .sampling import PACKAGE_RE

HOSTED_CONTRACT = 'harmony-hosted-target-v1'
TRANSITIONS = ('enter_mini_program', 'exit_mini_program', 'return_to_host',
               'switch_mini_program', 'host_restart', 'target_changed')


def hosted_capabilities():
    return {'contract_version': HOSTED_CONTRACT, 'selection': 'fresh_exact_host_process_snapshot',
        'metric_scope': 'original metric scope; no mini-program attribution',
        'mini_program_enumeration': 'unverified', 'mini_program_process_binding': 'unverified',
        'mini_program_render_binding': 'unverified', 'automatic_scene_detection': 'unavailable',
        'caller_lifecycle_markers': list(TRANSITIONS), 'boundary_action': 'stop; new selection/session required',
        'device_queries_added_by_wrapper': 0}


def _package(package):
    if not isinstance(package, str) or len(package.encode('utf-8')) > 256 or not PACKAGE_RE.fullmatch(package):
        raise ValueError('explicit exact host bundle required; process suffixes are not bundle targets')


def host_process_snapshot(apps_response, host_package):
    """Inspect exact returned ps rows; same-name prefixes are observations only."""
    _package(host_package)
    result = {'contract_version': HOSTED_CONTRACT, 'status': 'unavailable', 'host_package': host_package,
        'host_pids': [], 'related_processes': [], 'reason': None, 'mini_program_identity': 'unverified',
        'render_target': None, 'render_target_reason': 'no_validated_layer_or_mini_program_binding',
        'process_evidence_sha256': None, 'snapshot_received_host_monotonic_ns': None}
    if apps_response.get('status') != 'complete':
        return {**result, 'reason': 'running_apps_query_not_complete'}
    raw = (apps_response.get('evidence') or {}).get('processes')
    if not isinstance(raw, dict) or not all(key in raw for key in
            ('argv', 'returncode', 'stdout', 'stderr', 'timed_out', 'output_complete', 'output_limited')):
        return {**result, 'reason': 'complete_process_command_evidence_required'}
    response = CommandResult(**{key: tuple(value) if key == 'argv' else value
        for key, value in raw.items() if key in {field.name for field in fields(CommandResult)}})
    if not response.ok:
        return {**result, 'reason': 'process_command_failed_or_incomplete'}
    result['process_evidence_sha256'] = hashlib.sha256(response.stdout.encode()).hexdigest()
    result['snapshot_received_host_monotonic_ns'] = response.received_host_monotonic_ns
    rows = []
    for line in response.stdout.splitlines():
        parts = line.split()
        if len(parts) != 8 or not parts[1].isdecimal() or int(parts[1]) <= 0:
            continue
        name = parts[-1]
        if name != host_package and not name.startswith(host_package + ':'):
            continue
        if len(rows) >= 128 or len(name.encode()) > 512:
            return {**result, 'reason': 'host_process_observation_budget_exceeded'}
        rows.append({'pid': int(parts[1]), 'ppid': int(parts[2]) if parts[2].isdecimal() else None,
                     'name': name, 'relationship': 'exact_bundle_process' if name == host_package else 'name_prefix_only'})
    pids = sorted({row['pid'] for row in rows if row['name'] == host_package})
    result.update({'host_pids': pids, 'related_processes': rows})
    if not pids:
        return {**result, 'reason': 'host_not_running_in_snapshot'}
    app = next((app for app in apps_response.get('apps', []) if app.get('package') == host_package), None)
    if app is None or sorted(set(app.get('pids', []))) != pids:
        return {**result, 'reason': 'running_app_projection_mismatch'}
    return {**result, 'status': 'observed', 'reason': 'host_processes_only; no_mini_program_attribution'}


@dataclass(frozen=True)
class HostBinding:
    session_id: str
    connect_key: str
    host_package: str
    selected_pid: int
    process_evidence_sha256: str
    snapshot_received_host_monotonic_ns: int
    max_snapshot_age_ms: int = 30000

    def validate_request(self, request, *, now_ns=None):
        _package(self.host_package)
        if (request.session_id, request.connect_key, request.package) != (
                self.session_id, self.connect_key, self.host_package):
            raise ValueError('request differs from explicit host binding; new selection/session required')
        if type(self.selected_pid) is not int or self.selected_pid <= 0:
            raise ValueError('positive selected host PID required')
        now = time.monotonic_ns() if now_ns is None else now_ns
        stamp = self.snapshot_received_host_monotonic_ns
        if (type(stamp) is not int or type(now) is not int or type(self.max_snapshot_age_ms) is not int or
                not 1 <= self.max_snapshot_age_ms <= 30000 or not 0 <= now - stamp <= self.max_snapshot_age_ms * 1000000):
            raise ValueError('host snapshot stale or clock unavailable; refresh apps explicitly')


def select_host_binding(apps_response, session_id, connect_key, host_package, *, selected_pid=None, now_ns=None):
    if not isinstance(session_id, str) or not session_id or apps_response.get('connect_key') != connect_key:
        raise ValueError('explicit session and matching device snapshot required')
    snapshot = host_process_snapshot(apps_response, host_package)
    if snapshot['status'] != 'observed':
        raise ValueError(snapshot['reason'])
    pids = snapshot['host_pids']
    if selected_pid is None:
        if len(pids) != 1:
            raise ValueError('multiple host PIDs; explicit PID selection required')
        selected_pid = pids[0]
    if type(selected_pid) is not int or selected_pid not in pids:
        raise ValueError('selected PID is not an observed exact host process')
    binding = HostBinding(session_id, connect_key, host_package, selected_pid,
        snapshot['process_evidence_sha256'], snapshot['snapshot_received_host_monotonic_ns'])
    # Use the same validation at selection and immediately before capture.
    from .core import CaptureRequest
    binding.validate_request(CaptureRequest(session_id, connect_key, host_package), now_ns=now_ns)
    return binding


class HostedLifecycle:
    """One session, at most 64 markers; markers are caller declarations only."""
    def __init__(self, scene_ref=None, *, clock_ns=time.monotonic_ns):
        self._check_ref(scene_ref)
        self._lock = threading.RLock(); self._clock = clock_ns
        self._scene = scene_ref; self._session_scene = None
        self._state = 'unknown'; self._generation = 0; self._start_generation = None
        self._markers = deque(maxlen=64); self._omitted = 0
        self._stop = None; self._started = False; self._closed = False

    @staticmethod
    def _check_ref(value):
        if value is not None and (not isinstance(value, str) or not value or len(value.encode()) > 256 or
                                   any(ord(char) < 32 for char in value)):
            raise ValueError('scene_ref is a bounded caller annotation, not a detected app ID')

    def mark(self, transition, scene_ref=None):
        if transition not in TRANSITIONS:
            raise ValueError('unknown hosted lifecycle marker')
        self._check_ref(scene_ref)
        with self._lock:
            if self._closed:
                raise ValueError('closed session; use a new session/binding/lifecycle')
            self._generation += 1
            if scene_ref is not None:
                self._scene = scene_ref
            elif transition in ('exit_mini_program', 'return_to_host', 'host_restart', 'target_changed'):
                self._scene = None
            self._state = ('caller_declared_mini_program' if transition in ('enter_mini_program', 'switch_mini_program')
                else 'caller_declared_host' if transition in ('exit_mini_program', 'return_to_host')
                else 'caller_declared_' + transition)
            if len(self._markers) == self._markers.maxlen:
                self._omitted += 1
            self._markers.append({'transition': transition, 'scene_ref': scene_ref,
                'generation': self._generation, 'marked_host_monotonic_ns': self._clock(),
                'source': 'caller_declaration; not automatic device detection'})
            if self._stop is not None:
                self._stop.set()

    def begin(self, stop):
        with self._lock:
            if self._started or self._closed:
                raise ValueError('lifecycle cannot be reused or captured concurrently')
            self._started = True; self._start_generation = self._generation; self._stop = stop
            self._session_scene = self._scene

    def snapshot(self, *, include_markers=False):
        with self._lock:
            changed = self._start_generation is not None and self._start_generation != self._generation
            result = {'contract_version': HOSTED_CONTRACT,
                'requested_scene_ref': self._session_scene if self._started else self._scene,
                'latest_declared_scene_ref': self._scene, 'latest_declared_state': self._state,
                'annotation_source': 'caller_declared; not a verified mini-program name or ID',
                'session_start_generation': self._start_generation, 'current_generation': self._generation,
                'scene_boundary_observed': changed, 'new_session_required': changed,
                'mini_program_attribution': 'unknown', 'mini_program_process_id': None,
                'mini_program_render_target': None,
                'attribution_reason': 'host_selection_and_process_names_do_not_prove_mini_program_ownership',
                'tail_policy': 'retain fully validated host-only tail; scene coverage unknown',
                'marker_coverage': 'caller notification only; may miss or race real UI transitions'}
            if include_markers:
                result.update({'markers': deepcopy(list(self._markers)), 'markers_omitted': self._omitted})
            return result

    def close(self):
        with self._lock:
            self._stop = None; self._closed = True


class _HostBindingRejected(RuntimeError):
    pass


def collect_hosted(adapter, request, binding, lifecycle, emit, stop_event=None, *, observation=None):
    """Preserve host samples; never relabel them as mini-program-only metrics."""
    binding.validate_request(request)
    budget = getattr(adapter.client, 'output_budget_bytes', None)
    if type(budget) is not int or not 1 <= budget <= 2 * 1024 * 1024:
        raise ValueError('bounded HdcClient required for hosted capture')
    stop = stop_event if stop_event is not None else threading.Event()
    lifecycle.begin(stop)
    seq = points = batches = 0; template = None; guard_failure = None
    def context(include_markers=False):
        return {**lifecycle.snapshot(include_markers=include_markers), 'host_binding': asdict(binding),
                'collection_scope': 'explicit_host_process_selection; original per-metric scopes unchanged'}
    def deliver(event):
        size = 0
        for chunk in json.JSONEncoder(ensure_ascii=False, sort_keys=True, allow_nan=False,
                                      separators=(',', ':')).iterencode(event):
            size += len(chunk.encode('utf-8'))
            if size > 8 * 1024 * 1024:
                raise ValueError('hosted event exceeds adapter byte budget')
        return emit(event)
    def forward(event):
        nonlocal seq, points, batches, template, guard_failure
        if event['event_seq'] != seq:
            raise RuntimeError('adapter sequence changed unexpectedly')
        template = {key: value for key, value in event.items() if key not in ('payload', 'event', 'event_seq')}
        outgoing = deepcopy(event); payload = outgoing['payload']
        if event['event'] == 'sample_batch':
            for sample in payload['samples']:
                target = sample['target']
                if (target['app_id'] != binding.host_package or target['process_id'] != binding.selected_pid or
                        target['device_id']['value'] != binding.connect_key):
                    guard_failure = 'selected_host_pid_or_target_mismatch; whole batch rejected; refresh selection'
                    raise _HostBindingRejected(guard_failure)
        offered_context = context(event['event'] in ('session_info', 'session_end'))
        if event['event'] == 'sample_batch':
            for sample in payload['samples']:
                sample['hosted_target'] = deepcopy(offered_context)
        payload['hosted_target'] = offered_context
        accepted = deliver(outgoing)
        if accepted is False:
            return False
        seq += 1
        if event['event'] == 'sample_batch':
            points += len(payload['samples']); batches += 1
        return accepted
    try:
        try:
            return adapter.collect(request, forward, stop, observation=observation)
        except _HostBindingRejected:
            if guard_failure is None:
                raise
            # Adapter/core finally completed before the guard exception returns.
            result = CaptureResult('failed', guard_failure, points, batches)
            end = {**template, 'event': 'session_end', 'event_seq': seq, 'payload': {
                **asdict(result), 'failure': {'code': 'target_mismatch', 'reason': guard_failure},
                'local_core_finally_completed': True, 'remote_cleanup': 'unverified',
                'binding_guard_rejected': True, 'hosted_target': context(True),
                'platform_storage_completed': 'caller-owned; emit acknowledgement required'}}
            if deliver(end) is False:
                raise RuntimeError('emit rejected hosted failure terminal')
            return result
    finally:
        lifecycle.close()
