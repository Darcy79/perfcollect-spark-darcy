"""Ordinary App recording over one direct HDC sampling stream."""
from concurrent.futures import Future
from copy import deepcopy
import hashlib
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import re
import threading
import time

from . import __version__
from .adapter import ADAPTER_CONTRACT, ADAPTER_ID, _metric, _target
from .app_owned import select_app_metrics
from .core import CaptureResult
from .frame_jank import frame_interval_fields, game_frame_jank_metrics
from .hdc import HdcError, _RecordingStartupTiming, build_pid_recording_command, spooled_runner
from .hosted_target import host_process_snapshot, select_host_binding
from .incremental import IncrementalRounds
from .metrics import map_round, reported_logical_cpu_count
from .process_disk_io import ProcessDiskIo, bound_start_ticks, process_start_ticks as _start_ticks
from .raw_spool import owned_spool_archive
from .recording_lifecycle import APP_RECORDING_LIMITS, RecordingLimits
from .sampling_rates import metric_timing
from .stream_capture import StreamRequest, stream_readiness
from .wechat_game_fps import WECHAT_PACKAGE, WechatGameFps
from .wechat_submitter import MANUAL_RUNTIME_SOURCE, check_binding, check_process_instance, check_render_association

MODE = 'app_recording'
_STARTUP_SNAPSHOT_MAX_AGE_NS = 1_000_000_000
_LOCK = threading.Lock()
_ACTIVE_DEVICES = set()
_BINDING_RECHECK_S = 4
_BINDING_MAX_AGE_NS = 10_000_000_000


@dataclass(frozen=True)
class _BindingState:
    identity_checked_ns: int | None = None
    identity_reason: str | None = None
    render_checked_ns: int | None = None
    render_reason: str | None = None


class RecordingSinkError(RuntimeError):
    """A failed durable acknowledgement stopped the recording."""


class _RecordingFrozen(Exception):
    pass


def prepare_app_recording(adapter, apps_response, session_id, connect_key, package, *,
                          help_response, connection_generation, selected_pid=None, limits=None,
                          include_temperature=False, include_fps=False, include_network=False,
                          include_gpu=False, wechat_game=False, _binding=None, _screening=None, _runtime_candidates=None):
    if type(wechat_game) is not bool or (wechat_game and package != WECHAT_PACKAGE):
        raise ValueError('wechat_game requires the exact HarmonyOS WeChat package')
    if wechat_game and type(include_fps) is not bool:
        raise ValueError('include_fps must be bool')
    limits = APP_RECORDING_LIMITS if limits is None else limits
    limits.validate()
    process_name = package
    process_scope = 'wechat_host_process_unattributed'
    scope_reason = 'host_fallback_no_render_submitter'
    submitter = None
    if (wechat_game and _binding is not None and _binding.fresh()
            and (selected_pid is None or (_binding.source == MANUAL_RUNTIME_SOURCE and selected_pid == _binding.pid))):
        snapshot = host_process_snapshot(apps_response, package)
        rows = [row for row in snapshot['related_processes'] if row['pid'] == _binding.pid]
        if (apps_response.get('connect_key') == _binding.key == connect_key
                and snapshot['status'] == 'observed' and len(rows) == 1 and rows[0]['name'] == _binding.name):
            submitter = _binding
    if submitter is not None:
        pid, process_name = submitter.pid, submitter.name
        process_scope, scope_reason = submitter.scope, submitter.source
    else:
        pid = select_host_binding(apps_response, session_id, connect_key, package,
                                  selected_pid=selected_pid).selected_pid
    # StreamRequest carries the existing target, flag and help admission. Its
    # finite-window defaults do not control this recording's transport.
    request = StreamRequest(session_id, connect_key, package, pid,
                            process_name=process_name, connection_generation=connection_generation,
                            include_temperature=include_temperature, include_fps=False if wechat_game else include_fps,
                            include_network=include_network, include_gpu=include_gpu)
    verified = submitter is not None and submitter.verified
    admission = stream_readiness(request, apps_response, help_response)
    readiness = {name: admission[name] for name in (
        'command_family', 'help_sha256', 'target_snapshot_sha256', 'connection_generation')}
    target = {name: admission[name] for name in ('connect_key', 'package', 'pid', 'process_name')}
    return {'format': 'harmony-app-recording-preparation-v1', 'capture_mode': MODE,
            'target': target, 'options': request.metric_options, 'session_id': session_id,
            'readiness': readiness, 'limits': asdict(limits),
            'command': build_pid_recording_command(request.pid, **request.metric_options),
            'backend_executable': str(adapter.client.executable),
            'ordinary_recording': True, 'remote_cleanup': 'unverified',
            **({'wechat_game': True, 'wechat_game_fps': include_fps,
                'wechat_manual_pid': selected_pid, 'render_submitter_verified': verified,
                'recording_process_locked': submitter is not None,
                'process_scope': process_scope, 'process_scope_reason': scope_reason,
                'render_target': {'pid': pid, 'name': process_name, 'source': scope_reason, 'verified': True}
                    if verified else None,
                'render_target_reason': None if verified else scope_reason}
               if wechat_game else {}),
            **({'process_screening': _screening} if _screening is not None else {}),
            **({'wechat_runtime_candidates': _runtime_candidates} if _runtime_candidates is not None else {})}


def _shell(client, key, command, timeout=2):
    try:
        result = client.shell(key, command, timeout_s=timeout)
    except (OSError, HdcError) as exc:
        return None, {'command': command, 'exception': str(exc)[:512]}
    evidence = {**asdict(result), 'command': command}
    return result, evidence


def _processes(output):
    for line in output.splitlines():
        fields = line.split(maxsplit=8)
        if len(fields) >= 8 and fields[1].isascii() and fields[1].isdigit():
            yield int(fields[1]), fields[7]


def _collectors(output):
    return {pid for pid, name in _processes(output)
            if name.rsplit('/', 1)[-1].strip('[]') == 'SP_daemon'}


def _observe_collector(client, key, command, *, deadline, local_running=None):
    def probe(query):
        if local_running is not None and not local_running():
            return None, {'command': query, 'reason': 'local_stream_ended_during_identity_probe'}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, {'command': query, 'reason': 'collector_binding_deadline'}
        result, evidence = _shell(client, key, query, min(5, remaining))
        if time.monotonic() >= deadline:
            return None, {**evidence, 'reason': 'collector_binding_deadline'}
        return result, evidence

    ps, ps_evidence = probe('ps -ef')
    evidence = {'ps': ps_evidence}
    pids = _collectors(ps.stdout) if ps is not None and ps.ok else set()
    if len(pids) != 1:
        return None, {**evidence, 'reason': 'collector_not_uniquely_observed'}
    pid = next(iter(pids))
    stat = f'/proc/{pid}/stat'
    # Read the start identity on both sides of the complete NUL-delimited argv.
    # Hex preserves NUL boundaries through HDC text output.
    query = f'cat {stat} && od -An -v -tx1 /proc/{pid}/cmdline && cat {stat}'
    proc, evidence['proc'] = probe(query)
    if proc is None or not proc.ok:
        return None, {**evidence, 'reason': 'collector_identity_unavailable'}
    lines = proc.stdout.splitlines()
    if len(lines) < 3 or (ticks := _start_ticks(lines[0], pid)) is None or _start_ticks(lines[-1], pid) != ticks:
        return None, {**evidence, 'reason': 'collector_identity_changed_or_unreadable'}
    try:
        raw = bytes.fromhex(' '.join(lines[1:-1]))
        if not raw.endswith(b'\0'):
            raise ValueError()
        argv = raw[:-1].decode('utf-8').split('\0')
    except (UnicodeError, ValueError):
        return None, {**evidence, 'reason': 'collector_cmdline_unreadable'}
    actual = [argv[0].rsplit('/', 1)[-1], *argv[1:]]
    if actual != command.split():
        return None, {**evidence, 'reason': 'collector_command_mismatch'}
    if local_running is not None and not local_running():
        return None, {**evidence, 'reason': 'local_stream_ended_during_identity_probe'}
    return {'pid': pid, 'start_ticks': ticks, 'argv': argv}, evidence


def _observe_exit(client, key, owner, timeout=10):
    if owner is None:
        return 'unverified', {'reason': 'collector_identity_unbound'}
    pid = owner['pid']
    path = f'/proc/{pid}/stat'
    deadline = time.monotonic() + timeout
    attempts = 0
    while (remaining := deadline - time.monotonic()) > 0:
        result, evidence = _shell(client, key, f'cat {path}', min(3, remaining, timeout))
        attempts += 1
        evidence['attempts'] = attempts
        if time.monotonic() >= deadline:
            return 'unverified', {**evidence, 'reason': 'collector_exit_query_deadline'}
        if result is None or result.timed_out or not result.output_complete or result.output_limited:
            return 'unverified', {**evidence, 'reason': 'collector_exit_query_failed'}
        # HDC may merge remote stderr into stdout. Only an exact diagnostic
        # for this stat path is absence evidence.
        if re.fullmatch(rf"(?:(?:/bin/)?sh: )?cat: ['\"]?{re.escape(path)}['\"]?: No such file or directory",
                        result.combined_output):
            return 'owned_exit_observed', {**evidence, 'reason': 'collector_stat_absent'}
        if result.ok:
            ticks = _start_ticks(result.stdout, pid)
            if ticks is None:
                return 'unverified', {**evidence, 'reason': 'collector_stat_unrecognized'}
            if ticks != owner['start_ticks']:
                return 'owned_exit_observed', {**evidence, 'reason': 'collector_pid_reused'}
        else:
            return 'unverified', {**evidence, 'reason': 'collector_exit_query_failed'}
        time.sleep(max(0, min(.25, deadline - time.monotonic())))
    return 'unverified', {**evidence, 'reason': 'collector_still_present'} if attempts else {
        'reason': 'collector_exit_query_deadline'}


def collect_app_recording(adapter, preparation, emit, stop_event=None, *, spool_directory,
                          apps_response, help_response, authorized=False, transport=None):
    """Emit ordered public events after durable raw/index and receiver ACKs."""
    if authorized is not True:
        raise ValueError('explicit App recording authorization required')
    target = preparation['target']
    limits = RecordingLimits(**preparation['limits'])
    options = dict(preparation['options'])
    wechat_game = preparation.get('wechat_game', False)
    if wechat_game:
        options['include_fps'] = preparation.get('wechat_game_fps', False)
    binding = adapter._consume_wechat_preparation(preparation) if wechat_game else None
    if preparation.get('recording_process_locked') and (binding is None or not binding.fresh()):
        raise ValueError('render submitter evidence expired or already consumed; prepare again')
    selected_pid = preparation.get('wechat_manual_pid') if wechat_game else target['pid']
    current = prepare_app_recording(adapter, apps_response, preparation['session_id'],
        target['connect_key'], target['package'], selected_pid=selected_pid, limits=limits,
        help_response=help_response, connection_generation=preparation['readiness']['connection_generation'],
        wechat_game=wechat_game, _binding=binding, _screening=preparation.get('process_screening'),
        _runtime_candidates=preparation.get('wechat_runtime_candidates'), **options)
    if preparation != current:
        raise ValueError('App recording preparation differs from current evidence')
    path = Path(spool_directory).absolute()
    if path.exists() or path.is_symlink():
        raise FileExistsError('exclusive new App recording spool directory required')
    key = target['connect_key']
    with _LOCK:
        if key in _ACTIVE_DEVICES:
            raise ValueError('an App recording already owns this device in this backend')
        _ACTIVE_DEVICES.add(key)
    try:
        startup_snapshot = None
        if transport is None:
            startup_snapshot = adapter._consume_recording_target_snapshot(apps_response, key, stop_event)
        return _Recording(adapter.client, current, limits, emit, stop_event, path,
                          transport or spooled_runner, transport is not None, startup_snapshot, binding).run()
    finally:
        with _LOCK:
            _ACTIVE_DEVICES.remove(key)


class _Recording:
    def __init__(self, client, preparation, limits, emit, stop, path, transport, injected, startup_snapshot, binding):
        self.client = client
        self.preparation = preparation
        self.session = preparation['session_id']
        self.command = preparation['command']
        target = preparation['target']
        self.key = target['connect_key']
        self.request = StreamRequest(self.session, self.key, target['package'], target['pid'],
                                     process_name=target['process_name'], **preparation['options'])
        self.limits = limits
        self.emit = emit
        self.stop = stop
        self.close = threading.Event()
        self.binding = binding
        self.recording_process_instance = (
            hashlib.sha256(f'{self.session}\0{binding.token}'.encode()).hexdigest()
            if binding is not None else None)
        self.binding_state = _BindingState()
        self.binding_closed = threading.Event()
        self.binding_thread = None
        self.wechat_game = preparation.get('wechat_game', False)
        self.game_fps = (WechatGameFps(client, self.key, self.close, stop)
                         if preparation.get('wechat_game_fps') else None)
        disk_start_ticks = bound_start_ticks(binding, self.request.pid)
        self.process_disk = ProcessDiskIo(client, self.key, self.request.pid, self.request.expected_name,
                                         self.close, stop, start_ticks=disk_start_ticks)
        self.path = path
        self.transport = transport
        self.injected = injected
        self.startup_snapshot = startup_snapshot
        self.startup_timing = None if injected else _RecordingStartupTiming()
        self.decoder = IncrementalRounds(max_bytes=limits.max_raw_bytes, max_round_bytes=262144)
        self.owner = None
        self.identity_future = None
        self.identity_closed = threading.Event()
        self.owner_evidence = None
        self.identity_published = False
        self.collector_exit = None
        self.remote_cleanup = 'unverified'
        self.seq = self.count = 0
        self.cpu_count_reported = False
        self.last_time = None
        self.seen = {}
        self.chunk = {}
        self.stop_reason = None
        self.user_stop_observed_ns = None
        self.failure = None
        self.stdout_tail = b''
        self.stream_tails = {}
        self.result = None
        self.deadline = None
        self.local_started = False

    def send(self, kind, payload):
        event = {'contract_version': ADAPTER_CONTRACT, 'platform': 'harmonyos', 'adapter_id': ADAPTER_ID,
                 'adapter_version': __version__, 'session_id': self.session, 'event_seq': self.seq,
                 'event': kind, 'payload': deepcopy(payload)}
        try:
            ack = self.emit(event)
            if not isinstance(ack, dict) or ack.get('durable') is not True:
                raise RecordingSinkError('sink did not acknowledge durable storage')
        except Exception as exc:
            err = RecordingSinkError(f'sink_failure during {kind}')
            err.sample_count = self.count
            raise err from exc
        self.seq += 1

    def poll(self):
        self.publish_identity()
        if self.close.is_set():
            return
        if self.stop is not None and self.stop.is_set():
            self.stop_reason = 'user_stop'
            self.user_stop_observed_ns = time.monotonic_ns()
        elif self.binding_state.identity_reason == 'target_instance_changed':
            self.failure = 'target_instance_changed'
            self.close.set()
        elif self.deadline is not None and time.monotonic() >= self.deadline:
            self.stop_reason = 'max_duration'
        if self.stop_reason is not None:
            self.close.set()
        if self.close.is_set():
            self.binding_closed.set()

    def accept(self, item):
        self.poll()
        if self.close.is_set():
            raise _RecordingFrozen
        fields = item['fields']
        if (fields.get('ProcId') != str(self.request.pid)
                or fields.get('ProcAppName') != self.request.expected_name):
            self.failure = 'target_mismatch'
            self.close.set()
            raise _RecordingFrozen
        if not {'ProcCpuUsage', 'pss', 'timestamp'} <= fields.keys():
            self.failure = 'incomplete_source_round'
            self.close.set()
            raise _RecordingFrozen
        if self.wechat_game:
            fields = {key: value for key, value in fields.items() if key not in ('fps', 'fpsJitters', 'refreshrate')}
        native = map_round(fields, round_index=self.count, package=self.request.expected_name,
                           include_fps=self.request.include_fps)
        stamp = native['ts']
        if stamp is None or (self.last_time is not None and stamp <= self.last_time):
            self.failure = 'invalid_source_timestamp'
            self.close.set()
            raise _RecordingFrozen
        process_scope, scope_reason, render_target, identity_reason = self.game_attribution()
        if identity_reason == 'target_instance_changed':
            self.poll()
            raise _RecordingFrozen
        if self.wechat_game:
            native.pop('frame_intervals_ns')
            for key in ('fps', 'frame_intervals_ns', 'refreshrate'):
                native['metrics'].pop(key, None)
            for metric in native['metrics'].values():
                if metric['scope'] == 'process':
                    metric.update(scope=process_scope, scope_reason=scope_reason)
                    if identity_reason is not None:
                        metric.update(value=None, raw=None, reason_code=identity_reason)
        metrics = select_app_metrics(self.request, native['metrics'])
        batch = f'{self.session}:recording-round:{self.count}'
        segment = self.chunk['spool_segment']
        ref = {'format': 'harmony-owned-spool-ref-v1', 'directory': self.path.name,
               'raw_file': self.path.name + '/raw.bin', 'index_file': self.path.name + '/segments.jsonl',
               'through_segment': segment, 'scope': 'durable raw prefix before this point'}
        sample = {'sample_id': batch + ':sample:0', 'seq': self.count, 'index': 0,
                  'target': _target(self.request, native), 'metrics': metrics, 'native': native,
                  'metric_timing': metric_timing(metrics, stamp, self.seen),
                  'source_timestamp': {'value': stamp, 'unit': 'ms',
                                       'clock_domain': 'SP_daemon_timestamp_epoch_unverified'}}
        if not self.cpu_count_reported:
            cpu_count = reported_logical_cpu_count(fields, timestamp_ms=stamp)
            if cpu_count is not None:
                sample['cpu_count_observation'] = cpu_count
                self.cpu_count_reported = True
        if self.wechat_game:
            sample['target'].update(process_scope=process_scope, process_scope_reason=scope_reason,
                                    render_target=render_target,
                                    render_target_reason=None if render_target else scope_reason)
        if self.recording_process_instance is not None:
            sample['target']['recording_process_instance'] = self.recording_process_instance
        if self.binding is not None and identity_reason is None:
            sample['target']['process_instance'].update(
                value=self.recording_process_instance, status='observed', reason=None,
                coverage='startup_and_bounded_periodic_revalidation',
                binding_at_sample_time='recent_verified_instance')
            if self.binding.start_ticks is not None:
                sample['target']['process_instance'].update(
                    status='partial', reason='same_connection_pid_start_ticks',
                    coverage='same_recording_only',
                    binding_at_sample_time='recent_same_connection_recheck')
        disk_observation = self.process_disk.next_observation()
        if disk_observation is None:
            sample['observation_mode'] = 'metric_update'
        else:
            disk_metrics, disk_timing = disk_observation
            if identity_reason is not None:
                for key, metric in disk_metrics.items():
                    metric.pop('native_window', None)
                    metric.update(value=None, raw=None, reason_code=identity_reason,
                                  window={'value': None, 'unit': 's', 'reason': identity_reason})
                    disk_timing[key]['observation'] = 'missing_no_interpolation'
            native['metrics'].update(disk_metrics)
            metrics.update({key: _metric(item, key) for key, item in disk_metrics.items()})
            sample['metric_timing'].update(disk_timing)
        if self.game_fps is not None:
            fps = self.game_fps.next_metric()
            if fps is None:
                sample['observation_mode'] = 'metric_update'
            else:
                frame = fps.pop('frame_interval_observation', None)
                if frame is not None:
                    if isinstance(frame, dict):
                        intervals = frame.pop('intervals', None)
                        if intervals is not None:
                            sample['frame_intervals_ns'] = intervals
                    sample['frame_interval_observation'] = frame
                metrics['fps'] = fps
                game_jank = game_frame_jank_metrics(sample)
                # Publish the paired frame evidence only for a validated game Jank window.
                if frame is not None and not any(metric['reason_code'] is None for metric in game_jank.values()):
                    sample.pop('frame_intervals_ns', None)
                    sample.pop('frame_interval_observation', None)
                metrics.update({key: _metric(metric, key) for key, metric in game_jank.items()})
                sample['metric_timing']['fps'] = {
                    'requested_interval_ms': 1000,
                    'source_timestamp': {'value': fps['observed_host_monotonic_ns'], 'unit': 'ns',
                                         'clock_domain': 'host_monotonic'},
                    'observation': 'reported_value' if fps['value'] is not None else 'missing_no_interpolation',
                }
        elif self.request.include_fps and not self.injected:
            sample.update(frame_interval_fields(metrics))
        if self.startup_timing is not None and self.startup_timing.first_sample_validated_host_monotonic_ns is None:
            self.startup_timing.first_sample_validated_host_monotonic_ns = time.monotonic_ns()
        self.send('sample_batch', {'batch_id': batch, 'validation': 'passed', 'samples': [sample],
                   'capture_mode': MODE, 'stream_mode': 'independent_validated_rounds',
                   'host_received_monotonic_ns': self.chunk['received_host_monotonic_ns'],
                   'round_observation': {'local_process_running_at_read': self.chunk['local_process_running_at_read'],
                                         'raw_segment_id': segment['segment_id']},
                   'raw_evidence': {'text': json.dumps({'owned_spool_ref': ref}), 'owned_spool_ref': ref,
                                    'complete': False, 'reason': 'live prefix reference'}})
        self.count += 1
        self.last_time = stamp
        self.poll()
        if not self.close.is_set() and self.count >= self.limits.max_samples:
            self.stop_reason = 'max_samples'
            self.close.set()
        if self.close.is_set():
            raise _RecordingFrozen

    def game_attribution(self):
        if self.binding is None:
            return self.preparation.get('process_scope'), self.preparation.get('process_scope_reason'), None, None
        state = self.binding_state
        now = time.monotonic_ns()
        identity_reason = state.identity_reason
        if identity_reason is None and (state.identity_checked_ns is None
                                        or not 0 <= now - state.identity_checked_ns <= _BINDING_MAX_AGE_NS):
            identity_reason = 'target_instance_recheck_stale'
        reason = identity_reason or state.render_reason
        if reason is None and self.binding.source == 'live_binder_flush_correlation' and not self.binding.fresh():
            reason = 'render_submitter_evidence_expired'
        if reason is None and (state.render_checked_ns is None
                               or not 0 <= now - state.render_checked_ns <= _BINDING_MAX_AGE_NS):
            reason = 'render_submitter_recheck_stale'
        if reason is not None:
            scope = 'wechat_host_process_unattributed' if self.binding.name == WECHAT_PACKAGE else 'wechat_process_unattributed'
            return scope, reason, None, identity_reason
        return self.binding.scope, self.binding.source, self.preparation['render_target'], None

    def start_binding_monitor(self):
        def watch():
            while not self.binding_closed.wait(_BINDING_RECHECK_S):
                if self.close.is_set() or (self.stop is not None and self.stop.is_set()):
                    return
                identity_reason = check_process_instance(self.client, self.binding, self.binding_closed)
                checked_ns = time.monotonic_ns()
                if self.binding_closed.is_set():
                    return
                if identity_reason is not None:
                    self.binding_state = _BindingState(checked_ns, identity_reason)
                    if identity_reason == 'target_instance_changed':
                        return
                    continue
                self.binding_state = replace(self.binding_state, identity_checked_ns=checked_ns, identity_reason=None)
                render_reason = check_render_association(self.client, self.binding, self.binding_closed)
                if self.binding_closed.is_set():
                    return
                self.binding_state = replace(self.binding_state, render_checked_ns=time.monotonic_ns(),
                                             render_reason=render_reason)
        self.binding_thread = threading.Thread(target=watch, name='harmony-render-binding', daemon=True)
        self.binding_thread.start()

    def start_identity(self, stamp):
        self.identity_future = future = Future()
        local_running = self.chunk.get('local_process_running')
        deadline = min(self.deadline, stamp / 1e9 + self.limits.idle_timeout_s)
        if not callable(local_running):
            future.set_result((None, {'reason': 'local_stream_identity_unavailable'}))
            return

        def stream_running():
            return not self.close.is_set() and not self.identity_closed.is_set() and local_running()

        def probe():
            try:
                result = _observe_collector(self.client, self.key, self.command,
                                            deadline=deadline, local_running=stream_running)
            except Exception as exc:
                result = None, {'reason': 'collector_identity_probe_failed',
                                'exception': type(exc).__name__}
            future.set_result(result)

        worker = threading.Thread(target=probe, name='harmony-collector-identity', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            future.set_result((None, {'reason': 'collector_identity_worker_unavailable'}))

    def settle_identity(self):
        # A result that arrives after settlement can never authorize an exit probe.
        self.identity_closed.set()
        if self.identity_future is not None and self.owner_evidence is None:
            if self.identity_future.done():
                self.owner, self.owner_evidence = self.identity_future.result()
            else:
                self.owner_evidence = {'reason': 'collector_identity_pending_at_local_stream_end'}

    def publish_identity(self):
        if self.identity_published or self.identity_future is None:
            return
        if self.owner_evidence is None and self.identity_future.done():
            self.owner, self.owner_evidence = self.identity_future.result()
        if self.owner_evidence is not None:
            self.identity_published = True
            self.send('diagnostic', {'stage': 'recording_collector_identity',
                       'collector': self.owner, 'evidence': self.owner_evidence})

    def observe(self, stream, data, stamp):
        self.local_started = True
        self.poll()
        tail = (self.stream_tails.get(stream, b'') + data)[-1024:].lower()
        self.stream_tails[stream] = tail
        if any(text in tail for text in (b'disconnected', b'device not founded', b'device not found',
                                         b'no connected device', b'connect failed',
                                         b'connection reset', b'transport closed')):
            if stream == 'stderr' or b'[fail]' in tail:
                self.failure = 'device_disconnected'
                self.close.set()
        if stream != 'stdout':
            return
        self.stdout_tail = data[-1:]
        if self.close.is_set():
            return
        if self.identity_future is None and self.chunk['local_process_running_at_read']:
            self.start_identity(stamp)
        self.poll()
        if not self.close.is_set():
            try:
                self.decoder.feed(data, on_round=self.accept)
            except _RecordingFrozen:
                pass
            except ValueError:
                self.poll()
                if not self.close.is_set():
                    self.failure = 'invalid_source_round'
                    self.close.set()

    def terminal(self, status, reason):
        archive = None
        if self.local_started or (self.path / 'manifest.json').is_file() and status == 'failed':
            try:
                archive = owned_spool_archive(self.path, self.session)
                archive['control_location'] = 'recording_collector_identity and collector_exit public evidence'
                archive['remote_exit_proof'] = 'separate session_end collector exit evidence'
            except (ValueError, OSError, KeyError):
                status, reason = 'failed', 'raw_archive_failure'
        transport = asdict(self.result) if self.result is not None else None
        if transport is not None:
            transport.pop('stdout_prefix')
            transport.pop('stderr_prefix')
        timing = {}
        timing['process_disk_delivery'] = self.process_disk.summary()
        if self.startup_timing is not None:
            timing['startup_timing'] = {
                **asdict(self.startup_timing),
                'popen_return_to_stdout_scope': 'combined_hdc_device_and_host_pipe_read',
            }
        if self.game_fps is not None:
            timing['fps_window_delivery'] = self.game_fps.window_summary()
            timing['fps_gap_rechecks'] = self.game_fps.gap_recheck_summary()
            pending = self.game_fps.terminal_window_archive(self.user_stop_observed_ns)
            if pending['windows']:
                timing['fps_terminal_window_archive'] = pending
        result = CaptureResult(status, reason, self.count, self.count)
        self.send('session_end', {**asdict(result), 'capture_mode': MODE,
                   'capture_route': MODE, 'termination_kind': reason,
                   'stop_trigger': self.stop_reason,
                   'local_transport_started': self.local_started,
                   'truncated_tail': self.stdout_tail not in (b'', b'\n'),
                   'raw_complete': archive['raw_complete'] if archive else None,
                   'remote_cleanup': self.remote_cleanup, 'collector': self.owner,
                   'collector_exit': self.collector_exit, 'transport': transport, 'spool_archive': archive,
                   **timing})
        return result

    def preflight(self, snapshot=None):
        if self.startup_timing is not None:
            self.startup_timing.preflight_completed_host_monotonic_ns = None
        if snapshot is None:
            ps, evidence = _shell(self.client, self.key, 'ps -ef', 10)
        else:
            ps = snapshot
            evidence = {**asdict(ps), 'command': 'ps -ef'}
        error = None
        if ps is None or not ps.ok or not list(_processes(ps.stdout)):
            error = 'collector_preflight_unavailable'
        elif _collectors(ps.stdout):
            error = 'another_collector_already_present'
        elif (self.request.pid, self.request.expected_name) not in _processes(ps.stdout):
            error = 'target_mismatch'
        if error is None and self.binding is not None:
            error = check_binding(self.client, self.binding, self.stop or self.close, entrance=True)
        if error is None and self.startup_timing is not None:
            self.startup_timing.preflight_completed_host_monotonic_ns = time.monotonic_ns()
        self.send('diagnostic', {'stage': 'recording_preflight', 'evidence': evidence, 'reason': error,
                   'source': 'fresh_ps' if snapshot is None else 'startup_snapshot'})
        self.poll()
        return error

    def startup_snapshot_fresh(self):
        if self.startup_snapshot is None:
            return False
        stamp = self.startup_snapshot.received_host_monotonic_ns
        return type(stamp) is int and 0 <= time.monotonic_ns() - stamp <= _STARTUP_SNAPSHOT_MAX_AGE_NS

    def launch_with_startup_snapshot(self):
        # This runs in the transport after opening its spool, immediately
        # before Popen. Recheck after the durable diagnostic's callback.
        error = None
        if self.startup_snapshot_fresh():
            error = self.preflight(self.startup_snapshot)
        if not self.close.is_set() and not self.startup_snapshot_fresh():
            error = self.preflight()
        if not self.close.is_set() and error:
            self.failure = error
            self.close.set()
        if not self.close.is_set() and self.binding is not None:
            if not self.binding.fresh():
                self.failure = 'render_submitter_binding_lost'
                self.close.set()
            else:
                checked_ns = time.monotonic_ns()
                self.binding_state = _BindingState(identity_checked_ns=checked_ns, render_checked_ns=checked_ns)
                self.start_binding_monitor()
        self.deadline = time.monotonic() + self.limits.max_duration_s

    def run(self):
        self.send('session_info', {'capture_mode': MODE, 'capture_route': MODE,
                  'ordinary_recording': True, 'capture_request': self.preparation,
                  'limits': asdict(self.limits),
                  'command': self.command, 'remote_cleanup': 'unverified',
                  'transport_origin': 'injected' if self.injected else 'direct_hdc',
                  **({key: self.preparation[key] for key in ('render_target', 'render_target_reason', 'process_screening',
                                                           'wechat_runtime_candidates')
                      if key in self.preparation} if self.wechat_game else {})})
        self.poll()
        if self.close.is_set():
            return self.terminal('cancelled', 'stop_before_start')
        launch_options = {}
        if self.startup_timing is not None:
            launch_options['startup_timing'] = self.startup_timing
        if self.binding is not None:
            # The binding needs a fresh startup ps and a single device-side recheck.
            self.startup_snapshot = None
        if self.binding is not None or self.startup_snapshot_fresh():
            launch_options['before_launch'] = self.launch_with_startup_snapshot
        else:
            error = self.preflight()
            if self.close.is_set():
                return self.terminal('cancelled', 'stop_before_start')
            if error:
                return self.terminal('failed', error)
            self.deadline = time.monotonic() + self.limits.max_duration_s

        argv = (self.client.executable, '-t', self.key, 'shell', self.command)
        try:
            try:
                self.result = self.transport(argv, self.limits.max_duration_s, self.path,
                    max_raw_bytes=self.limits.max_raw_bytes, max_segments=self.limits.max_segments,
                    max_index_bytes=self.limits.max_index_bytes, idle_timeout_s=self.limits.idle_timeout_s,
                    stop_event=self.close, on_poll=self.poll, on_chunk=self.observe,
                    on_chunk_state=self.chunk.update, drain_on_stop=True, **launch_options)
            finally:
                self.binding_closed.set()
                self.process_disk.close()
                self.settle_identity()
                if self.binding_thread is not None:
                    self.binding_thread.join(timeout=3)
                if self.game_fps is not None:
                    self.game_fps.close()
            self.publish_identity()
        except RecordingSinkError as exc:
            exc.remote_cleanup, exc.collector_exit = _observe_exit(self.client, self.key, self.owner)
            raise
        except OSError:
            self.publish_identity()
            self.remote_cleanup, self.collector_exit = _observe_exit(self.client, self.key, self.owner)
            return self.terminal('failed', 'local_transport_or_spool_error')

        self.local_started = self.result.local_process_id is not None
        if not self.local_started and self.result.stop_requested:
            if self.failure:
                return self.terminal('failed', self.failure)
            return self.terminal('cancelled', 'stop_before_start')
        if self.result.local_process_reaped:
            self.remote_cleanup, self.collector_exit = _observe_exit(self.client, self.key, self.owner)
        if self.result.quota_exceeded:
            return self.terminal('failed', 'raw_quota_exceeded')
        if self.failure:
            return self.terminal('failed', self.failure)
        if not self.result.local_process_reaped:
            return self.terminal('failed', 'local_transport_not_reaped')
        if (self.result.stop_requested and self.stop_reason) or self.result.reason == 'timeout':
            reason = self.stop_reason or 'max_duration'
            self.stop_reason = reason
            if self.remote_cleanup != 'owned_exit_observed':
                return self.terminal('failed', 'collector_exit_unverified')
            return self.terminal('cancelled' if reason == 'user_stop' else 'complete', reason)
        if self.result.reason == 'idle_timeout':
            return self.terminal('failed', 'source_idle_timeout')
        return self.terminal('failed', 'source_ended_early')
