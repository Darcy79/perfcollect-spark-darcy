"""Short-lived, adapter-owned binding for an exact visible game queue."""
from __future__ import annotations

from dataclasses import dataclass
import threading
import re
import time

from .hdc import CommandResult, HdcError
from .hosted_target import host_process_snapshot
from .provenance import process_identity
from .render_surface import _surface_layers, _surface_queue
from .wechat_game_fps import WECHAT_PACKAGE

LEASE_NS = 30_000_000_000
TRACE_NS = 4_000_000_000
TRACE_BYTES = 12 * 1024 * 1024
CPU_SCREEN_SOURCE = "layer_owner_cpu_corroborated"
MANUAL_RUNTIME_SOURCE = 'manual_wechat_runtime_candidate'
_XWEB_NAME = re.compile(re.escape(WECHAT_PACKAGE) + r':Native_libxwebcore[0-9]+')
_TRACE_CANDIDATES = 4
_RECORD = re.compile(r'^.*?-(\d+)\s+\(\s*(\d+)\)\s+\[[0-9]+\].*?'
                     r'\s+([0-9]+\.[0-9]+):\s+(\w+):\s+(.*)$')
_SEND = re.compile(r'\btransaction=(\d+) dest_node=\d+ dest_proc=(\d+) dest_thread=(\d+) reply=([01])\b')
_FLUSH = re.compile(r'B\|(\d+)\|H:FlushBuffer name: (\S+) queueId: (\d+) sequence: \d+(?:\|.*)?')
_RENDER = re.compile(r'^(?:/system/bin/)?render_service$')


@dataclass(frozen=True)
class Submitter:
    key: str
    name: str
    pid: int
    token: str
    layer: tuple
    queue_id: str | None
    source: str
    received_ns: int
    start_ticks: int | None = None

    @property
    def verified(self):
        return self.source not in (CPU_SCREEN_SOURCE, MANUAL_RUNTIME_SOURCE)

    @property
    def scope(self):
        if not self.verified:
            return 'wechat_host_process_unattributed' if self.name == WECHAT_PACKAGE else 'wechat_process_unattributed'
        return 'wechat_host_process' if self.name == WECHAT_PACKAGE else 'wechat_render_subprocess'

    def fresh(self):
        return 0 <= time.monotonic_ns() - self.received_ns <= LEASE_NS


def _stopped(stop):
    return stop is not None and stop.is_set()


def _node(client, key, stop, *, allow_layer_only=False):
    if _stopped(stop):
        return None
    surfaces = client.render_service_surfaces(key, stop_event=stop)
    if not surfaces.ok or _stopped(stop):
        return None
    layers = _surface_layers(surfaces.stdout)
    visible = [layer for layer in layers if layer['visible'] is True]
    if len(visible) != 1:
        return None
    layer, = visible
    if sum(item['name'] == layer['name'] for item in layers) != 1:
        return None
    identity = layer['name'], layer['node_id'], layer['layer_id']
    queue, producer, reason = _surface_queue(surfaces.stdout, layer)
    if reason in ('ambiguous_queue', 'ambiguous_producer') or (queue is None and not allow_layer_only):
        return None
    return identity, queue, producer


def _trace_submitter(text, name, queue, server):
    """Correlate exact synchronous Binder sends and receives around each queue flush."""
    if len(text.encode('utf-8')) > TRACE_BYTES or '# tracer:' not in text:
        return None
    sent, active, submitters = {}, {}, set()
    matched = 0
    for line in text.splitlines():
        record = _RECORD.match(line)
        if not record:
            continue
        tid, tgid, stamp, event, detail = record.groups()
        if event == 'binder_transaction':
            info = _SEND.search(detail)
            if not info:
                continue
            transaction, destination, dest_thread, reply = info.groups()
            if reply == '0' and destination == server:
                if transaction in sent or len(sent) >= 32768:
                    return None
                sent[transaction] = (tid, tgid, float(stamp), dest_thread)
            elif reply == '1' and tgid == server and tid in active:
                client, pid, received, count = active.pop(tid)
                if count:
                    if (destination, dest_thread) != (pid, client) or float(stamp) < received:
                        return None
                    matched += count
                    submitters.add(pid)
        elif event == 'binder_transaction_received' and tgid == server:
            if tid in active and active[tid][3]:
                return None
            active.pop(tid, None)
            received = re.fullmatch(r'transaction=(\d+)', detail.strip())
            candidate = sent.pop(received[1], None) if received else None
            if candidate:
                client, pid, begun, dest_thread = candidate
                if float(stamp) < begun or dest_thread not in ('0', tid):
                    return None
                active[tid] = client, pid, float(stamp), 0
        elif event == 'tracing_mark_write':
            flush = _FLUSH.fullmatch(detail)
            if not flush or flush[2] != name or flush[3] != queue:
                continue
            if tgid != server or tid not in active or float(stamp) < active[tid][2]:
                return None
            client, pid, received, count = active[tid]
            active[tid] = client, pid, received, count + 1
    if matched < 2 or len(submitters) != 1 or any(item[3] for item in active.values()):
        return None
    return int(submitters.pop())


def _snapshot(adapter, key, stop):
    apps = adapter.recording_target_snapshot(key, stop)
    return apps, host_process_snapshot(apps, WECHAT_PACKAGE)


def _candidate(snapshot, pid):
    if snapshot['status'] != 'observed':
        return None
    rows = [row for row in snapshot['related_processes'] if row['pid'] == pid]
    return rows[0]['name'] if len(rows) == 1 else None


def _stat_screen_row(line):
    row = re.fullmatch(r'([0-9]+) \(.*\) ([^\r\n]+)', line)
    if row is None:
        raise ValueError('proc_stat_unreadable')
    tail = row[2].split()
    if len(tail) < 20 or any(re.fullmatch(r'[0-9]{1,24}', tail[index]) is None for index in (11, 12, 19)):
        raise ValueError('proc_stat_unreadable')
    pid, ticks = int(row[1]), int(tail[19])
    if ticks <= 0:
        raise ValueError('proc_stat_unreadable')
    return pid, ticks, int(tail[11]) + int(tail[12])


def _runtime_rows(apps, key):
    snapshot = host_process_snapshot(apps, WECHAT_PACKAGE)
    stamp = snapshot['snapshot_received_host_monotonic_ns']
    if (apps.get('connect_key') != key or snapshot['status'] != 'observed'
            or type(stamp) is not int or not 0 <= time.monotonic_ns() - stamp <= LEASE_NS):
        return []
    return [row for row in snapshot['related_processes'] if _XWEB_NAME.fullmatch(row['name'])]


def _candidate_ticks(client, key, pids, stop):
    probe = getattr(client, 'wechat_candidate_stats', None)
    if not pids or _stopped(stop) or probe is None:
        return {}
    if stop is None:
        stop = threading.Event()
    try:
        result = probe(key, pids, stop_event=stop)
        if not result.ok or _stopped(stop):
            return {}
        ticks = {}
        for line in result.stdout.splitlines():
            pid, start_ticks, _ = _stat_screen_row(line)
            if pid not in pids or pid in ticks:
                return {}
            ticks[pid] = start_ticks
        return ticks
    except (OSError, HdcError, ValueError):
        return {}


def runtime_candidates(client, key, apps, evidence, stop):
    rows = _runtime_rows(apps, key)
    pids = sorted(row['pid'] for row in rows)
    if not pids:
        return []
    if len(pids) > 8 or len(pids) != len(set(pids)) or pids[-1] >= 2**31:
        return []
    ticks = evidence.get('stat_ticks')
    if ticks is None:
        ticks = _candidate_ticks(client, key, pids, stop)
    candidates = []
    for row in rows:
        pid, name = row['pid'], row['name']
        candidates.append({'pid': pid, 'process_name': name, 'parent_pid': row['ppid'],
                           'process_instance': {'start_ticks': ticks.get(pid), 'scope': 'same_hdc_connection',
                                                'source': '/proc/PID/stat:starttime'},
                           'manual_selectable': pid in ticks,
                           'layer_creator_observed': pid == evidence.get('owner_pid'),
                           'runtime_role': None, 'game_association': None})
    return candidates


def manual_runtime_binding(client, key, apps, pid, expected_ticks, stop):
    if type(pid) is not int or type(expected_ticks) is not int or expected_ticks <= 0:
        raise ValueError('manual WeChat runtime selection requires numeric PID and start ticks')
    rows = [row for row in _runtime_rows(apps, key) if row['pid'] == pid]
    ticks = _candidate_ticks(client, key, [pid], stop).get(pid) if len(rows) == 1 else None
    if ticks != expected_ticks:
        raise ValueError('fresh WeChat runtime candidate process instance required for manual recording')
    return Submitter(key, rows[0]['name'], pid, f'connection_stat:{pid}:{ticks}', (), None,
                     MANUAL_RUNTIME_SOURCE, time.monotonic_ns(), ticks)


def _screen_rows(responses, pids):
    rounds = []
    for response in responses:
        lines = response.stdout.splitlines()
        rows = {}
        for line in lines:
            try:
                pid, ticks, total = _stat_screen_row(line)
            except ValueError:
                continue
            if pid not in pids or pid in rows:
                raise ValueError('candidate_stat_ambiguous')
            rows[pid] = ticks, total
        if not response.ok:
            errors = response.combined_output
            reported = {int(pid) for pid in re.findall(r'/proc/([0-9]+)/stat\b', errors)}
            if (response.output_complete and not response.output_limited
                    and (reported.intersection(pids) or (rows and len(rows) != len(pids)))):
                raise ValueError('candidate_stat_unreadable')
            raise ValueError('cpu_screen_query_failed')
        if len(rows) != len(pids):
            raise ValueError('candidate_stat_missing')
        if len(lines) != len(pids):
            raise ValueError('candidate_stat_ambiguous')
        rounds.append(rows)

    before, after = rounds
    if any(before[pid][0] != after[pid][0] or after[pid][1] < before[pid][1] for pid in pids):
        raise ValueError('candidate_instance_changed')
    return {pid: (after[pid][0], after[pid][1] - before[pid][1]) for pid in pids}


def _cpu_screen(client, key, node, apps, stop, diagnostic, runtime_evidence):
    layer, queue, _ = node
    owner = layer[1] >> 32
    snapshot = host_process_snapshot(apps, WECHAT_PACKAGE)
    candidates = snapshot['related_processes']
    pids = sorted(row['pid'] for row in candidates)
    diagnostic.update(candidate_count=len(pids), elapsed_ms=0)
    received = snapshot['snapshot_received_host_monotonic_ns']
    if (apps.get('connect_key') != key or snapshot['status'] != 'observed' or type(received) is not int
            or not 0 <= time.monotonic_ns() - received <= LEASE_NS):
        return None, 'process_snapshot_unavailable'
    if not 1 <= len(pids) <= 8 or len(pids) != len(set(pids)) or pids[-1] >= 2**31:
        return None, 'candidate_budget_or_ambiguity'
    if owner not in pids:
        return None, 'layer_owner_not_in_candidates'
    if _stopped(stop):
        return None, 'cancelled'
    started = time.monotonic_ns()
    try:
        responses = client.wechat_cpu_screen(key, pids, stop_event=stop)
    except (OSError, HdcError):
        responses = ()
    ended = time.monotonic_ns()
    diagnostic['elapsed_ms'] = (ended - started) // 1_000_000
    if _stopped(stop):
        return None, 'cancelled'
    if ended - started > 2_000_000_000 or any(result.timed_out for result in responses):
        return None, 'cpu_screen_timeout'
    if len(responses) != 2:
        return None, 'cpu_screen_query_failed'
    try:
        deltas = _screen_rows(responses, pids)
    except ValueError as exc:
        return None, str(exc)
    if runtime_evidence is not None:
        runtime_evidence['stat_ticks'] = {pid: ticks for pid, (ticks, _) in deltas.items()}
    ticks, activity = deltas[owner]
    if activity <= 0:
        return None, 'layer_owner_cpu_inactive'
    competitors = [delta for pid, (_, delta) in deltas.items() if pid != owner]
    if any(delta > activity for delta in competitors):
        return None, 'layer_owner_not_cpu_leader'
    if activity in competitors:
        return None, 'cpu_leader_tied'
    name = _candidate(snapshot, owner)
    return Submitter(key, name, owner, f'connection_stat:{owner}:{ticks}', layer, queue, CPU_SCREEN_SOURCE, ended, ticks), None


def bind_wechat_render_submitter(adapter, key, *, stop_event=None, trace_capture=None,
                                 prepared_apps=None, screen_diagnostic=None, runtime_evidence=None):
    """Bind from live observations. A supplied trace recorder must own an exclusive lease."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError('explicit HDC connect key required')
    client = adapter.client
    if _stopped(stop_event):
        if screen_diagnostic is not None:
            screen_diagnostic.update(candidate_count=0, elapsed_ms=0, reason='cancelled')
        return None, 'cancelled'
    # An Event also selects the bounded RenderService runner for explicit diagnostics.
    if stop_event is None:
        stop_event = threading.Event()
    node = _node(client, key, stop_event, allow_layer_only=prepared_apps is not None)
    if node is None:
        if screen_diagnostic is not None:
            screen_diagnostic.update(candidate_count=0, elapsed_ms=0,
                                     reason='cancelled' if _stopped(stop_event) else 'render_layer_unavailable')
        return None, 'render_queue_unavailable'
    layer, queue, pid = node
    if runtime_evidence is not None:
        runtime_evidence['owner_pid'] = layer[1] >> 32
    proof_ns = time.monotonic_ns()
    if pid is None and trace_capture is None:
        if prepared_apps is None:
            return None, 'producer_pid_unavailable'
        binding, reason = _cpu_screen(client, key, node, prepared_apps, stop_event, screen_diagnostic, runtime_evidence)
        if binding is not None and _XWEB_NAME.fullmatch(binding.name):
            binding, reason = None, 'runtime_candidate_render_association_unverified'
        screen_diagnostic['reason'] = reason
        return binding, reason
    if prepared_apps is None:
        apps, before = _snapshot(adapter, key, stop_event)
    else:
        apps, before = prepared_apps, host_process_snapshot(prepared_apps, WECHAT_PACKAGE)
    source = 'render_service_producer_pid'
    token = None
    if pid is None and trace_capture is not None:
        candidates = before['related_processes'] if before['status'] == 'observed' else []
        servers = [parts[1] for line in apps.get('evidence', {}).get('processes', {}).get('stdout', '').splitlines()
                   if len(parts := line.split()) == 8 and parts[1].isdigit() and _RENDER.fullmatch(parts[7])]
        if not 1 <= len(candidates) <= _TRACE_CANDIDATES or len(servers) != 1:
            return None, 'trace_candidate_set_unavailable'
        tokens = {}
        for row in candidates:
            if _stopped(stop_event):
                return None, 'cancelled'
            identity = process_identity(client, key, row['pid'], stop_event=stop_event)
            tokens[row['pid']] = identity['token']
        if not all(tokens.values()) or _stopped(stop_event):
            return None, 'process_instance_unavailable'
        began = time.monotonic_ns()
        try:
            trace = trace_capture(key, timeout_s=TRACE_NS / 1e9, max_bytes=TRACE_BYTES, stop_event=stop_event)
        except (OSError, HdcError):
            return None, 'live_trace_unavailable'
        ended = time.monotonic_ns()
        if (not isinstance(trace, CommandResult) or not trace.ok or not isinstance(trace.started_host_monotonic_ns, int)
                or not isinstance(trace.received_host_monotonic_ns, int)
                or not began <= trace.started_host_monotonic_ns < trace.received_host_monotonic_ns <= ended
                or ended - began > TRACE_NS or _stopped(stop_event)):
            return None, 'live_trace_unavailable'
        pid = _trace_submitter(trace.stdout, layer[0], queue, servers[0])
        token = tokens.get(pid)
        if token is None:
            return None, 'trace_submitter_unverified'
        source = 'live_binder_flush_correlation'
        proof_ns = trace.received_host_monotonic_ns
    name = _candidate(before, pid)
    if name is None or _stopped(stop_event):
        return None, 'submitter_not_in_wechat_snapshot'
    instance = process_identity(client, key, pid, stop_event=stop_event)
    if not instance['token'] or (token is not None and token != instance['token']):
        return None, 'submitter_instance_unverified'
    snapshot = before
    if source == 'live_binder_flush_correlation':
        if _node(client, key, stop_event) != node:
            return None, 'render_queue_changed'
        _, snapshot = _snapshot(adapter, key, stop_event)
    if _candidate(snapshot, pid) != name or _stopped(stop_event):
        return None, 'submitter_not_in_fresh_wechat_snapshot'
    stamp = snapshot['snapshot_received_host_monotonic_ns']
    now = time.monotonic_ns()
    if (type(stamp) is not int or not 0 <= now - stamp <= LEASE_NS
            or not 0 <= now - proof_ns <= LEASE_NS):
        return None, 'submitter_snapshot_stale'
    return Submitter(key, name, pid, instance['token'], layer, queue, source, proof_ns), None


def check_process_instance(client, binding, stop_event):
    if _stopped(stop_event):
        return 'cancelled'
    try:
        if binding.start_ticks is not None:
            stat = client.wechat_process_stat(binding.key, binding.pid, stop_event=stop_event)
            if not stat.ok:
                return 'target_instance_unverified'
            try:
                pid, ticks, _ = _stat_screen_row(stat.stdout.strip())
            except ValueError:
                return 'target_instance_unverified'
            if pid != binding.pid or ticks != binding.start_ticks:
                return 'target_instance_changed'
        else:
            instance = process_identity(client, binding.key, binding.pid, stop_event=stop_event)['token']
            if instance is None:
                return 'target_instance_unverified'
            if instance != binding.token:
                return 'target_instance_changed'
    except (OSError, HdcError):
        return 'target_instance_unverified'
    return 'cancelled' if _stopped(stop_event) else None


def check_render_association(client, binding, stop_event):
    if _stopped(stop_event):
        return 'cancelled'
    if binding.source == MANUAL_RUNTIME_SOURCE:
        return None
    if binding.source == 'live_binder_flush_correlation' and not binding.fresh():
        return 'render_submitter_evidence_expired'
    try:
        expected_pid = binding.pid if binding.source == 'render_service_producer_pid' else None
        current = _node(client, binding.key, stop_event, allow_layer_only=not binding.verified)
        if _stopped(stop_event):
            return 'cancelled'
        if current != (binding.layer, binding.queue_id, expected_pid):
            return 'render_submitter_binding_lost'
    except (OSError, HdcError):
        return 'render_submitter_revalidation_failed'
    return None


def check_binding(client, binding, stop_event, *, entrance=False):
    if entrance and not binding.fresh():
        return 'render_submitter_evidence_expired'
    return (check_process_instance(client, binding, stop_event)
            or check_render_association(client, binding, stop_event))
