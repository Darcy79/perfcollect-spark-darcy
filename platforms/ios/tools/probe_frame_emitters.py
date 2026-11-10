"""Opt-in, one-tap Activity emitter audit. Report only bounded PID/event counts."""
import argparse
import asyncio
import ctypes as ct
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DLL = ROOT / 'native/activity_emitter_audit/build/activity_decoder.dll'
DURATION_S = 8
HARD_TIMEOUT_S = 45
WIRE_LIMIT = 64 * 1024 * 1024
DATA_LIMIT = 24 * 1024 * 1024
ROW_LIMIT = 400000
EVENTS = ('', 'PresentedFrameStats', 'CAMetalLayerMetadata', 'ImageQueueInsert',
          'ImageQueueSample', 'FrameUpdate')
TABLES = ('', 'os-signpost', 'os-signpost-arg')
SHAPES = ('unknown', 'tuple_first_u64', 'scalar_pid', 'tuple_first_padded_u64')
MAX_CANDIDATES = 16
MAX_HITS = 128
MAX_PROCESSES = 4096
MAX_REPLAY_BYTES = 4 * 1024 * 1024
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectios import native_activity_decoder as native
from perfcollectios.frame_queue_evidence import QueueEvidence


class Hit(ct.Structure):
    _fields_ = [('pid', native.U64), ('count', native.U64), ('event', native.U32),
                ('table', native.U32), ('shape', native.U32), ('alternative_column', native.U32)]


class Counts(ct.Structure):
    _fields_ = [(key, native.U64) for key in ('production_target_rows', 'omitted_candidate_rows',
                                             'omitted_other_rows')] + [
        ('candidate_n', native.U32), ('other_n', native.U32), ('pids_n', native.U32),
        ('pids', native.U32 * MAX_CANDIDATES),
        ('candidates', Hit * MAX_HITS), ('others', Hit * MAX_HITS),
        ('detail_host', native.U32), ('detail_system', native.U32), ('detail_rows', native.U32),
        ('detail_omitted', native.U32), ('detail_callback', native.PTR)]


class AuditDecoder(native.Decoder):
    def __init__(self, target, pids, dll=DLL):
        if not 1 <= len(pids) <= MAX_CANDIDATES or target not in pids:
            raise ValueError('Explicit candidate list must contain target')
        super().__init__(target, dll=dll)
        self.close()
        try:
            self.lib.ad_emitter_audit_abi.argtypes = []
            self.lib.ad_emitter_audit_abi.restype = native.U32
            if self.lib.ad_emitter_audit_abi() != 2:
                raise ValueError('Diagnostic ABI mismatch')
            create = self.lib.ad_emitter_audit_create
            create.argtypes = [native.U32, ct.POINTER(native.U32), native.U32, native.PTR,
                               native.PTR, ct.POINTER(Counts)]
            create.restype = native.PTR
            self.lib.ad_continuous_feed.argtypes = [native.PTR, native.PTR, native.U64, native.U64]
            self.lib.ad_continuous_feed.restype = ct.c_int
            self.counts = Counts()
            self.vm = create(target, (native.U32 * len(pids))(*pids), len(pids),
                             ct.cast(self._crt.malloc, native.PTR), ct.cast(self._crt.free, native.PTR),
                             ct.byref(self.counts))
            if not self.vm:
                raise ValueError('Diagnostic VM allocation failed')
        except BaseException:
            self.close()
            raise

    def select_candidates(self, pids):
        if not 1 <= len(pids) <= MAX_CANDIDATES or self.metrics()['input_bytes']:
            raise ValueError('Candidate replacement requires a fresh audit VM')
        self.counts.pids[:len(pids)] = pids
        self.counts.pids_n = len(pids)

    def feed(self, blob, seq=1):
        if type(blob) is not bytes or len(blob) > 1024 * 1024:
            raise ValueError('Expected at most 1 MiB of original DATA')
        if self.on_row is not None:
            self._row_base = self.metrics()['rows']
            self._materialized = 0
        if not self.lib.ad_continuous_feed(self.vm, blob, len(blob), seq):
            if self._callback_error is not None:
                raise self._callback_error
            raise native.NativeError(self.metrics())

    def enable_queue_evidence(self, host, system, sink):
        configure = self.lib.ad_emitter_audit_detail
        configure.argtypes = [native.PTR, native.U32, native.U32, native.ROW]
        configure.restype = ct.c_int
        if not configure(self.vm, host, system, self._callback):
            raise ValueError('Unable to enable bounded queue evidence')
        self.on_row = sink

    def summary(self):
        counts = self.counts

        def rows(hits, n):
            return [{'pid': hit.pid or None, 'count': hit.count, 'event': EVENTS[hit.event],
                     'table': TABLES[hit.table], 'pid_shape': SHAPES[hit.shape],
                     'alternative_name_column': bool(hit.alternative_column)} for hit in hits[:n]]

        metrics = self.metrics()
        return {'production_target_rows': counts.production_target_rows,
                'candidate_hits': rows(counts.candidates, counts.candidate_n),
                'other_hits': rows(counts.others, counts.other_n),
                'omitted_candidate_rows': counts.omitted_candidate_rows,
                'omitted_other_rows': counts.omitted_other_rows,
                'vm': {key: metrics[key] for key in ('input_bytes', 'rows', 'signpost_rows', 'signpost_arg_rows',
                                                      'carry_bytes', 'error_code', 'seq', 'opcode_offset')}}


class ProcessSnapshotError(ValueError):
    def __init__(self, code, snapshot=None):
        super().__init__(code)
        self.code = code
        self.snapshot = snapshot


def refresh_candidates(rows, target, pids, names, expected):
    """Check a prior PID against a fresh, single DeviceInfo snapshot."""
    from pymobiledevice3.dtx.ns_types import NSDate

    if not isinstance(rows, list) or len(rows) > MAX_PROCESSES:
        raise ProcessSnapshotError('invalid_process_snapshot')
    selected = {}
    requested = set(pids)
    for row in rows:
        if type(row) is not dict:
            continue
        pid, name = row.get('pid'), row.get('name')
        if type(pid) is not int or not 0 < pid < 2**31:
            continue
        if pid not in requested and (type(name) is not str or name not in names):
            continue
        if pid in selected:
            raise ProcessSnapshotError('ambiguous_candidate_pid')
        if len(selected) >= MAX_CANDIDATES:
            raise ProcessSnapshotError('candidate_limit')
        instance = {}
        for key in ('uniqueID', 'startAbsTime'):
            value = row.get(key)
            if type(value) is int and 0 < value < 2**64:
                instance[key] = value
        date = row.get('startDate')
        if isinstance(date, NSDate) and math.isfinite(date.timestamp) and date.timestamp > 0:
            instance['startDate_cocoa_seconds'] = date.timestamp
        path = row.get('path') or row.get('realAppName')
        selected[pid] = ({'pid': pid, 'name': name if type(name) is str and 0 < len(name) <= 160 else None,
                          'instance': instance}, path)
    snapshot = {'target': selected[target][0] if target in selected else None,
                'candidates': [selected[pid][0] for pid in sorted(selected)],
                'missing_requested_candidate_pids': sorted(requested - selected.keys())}
    if target not in selected:
        raise ProcessSnapshotError('target_pid_missing', snapshot)
    target_row, path = selected[target]
    if (target_row['name'] != expected['name'] or
            (expected.get('path') is not None and path != expected['path']) or
            any(target_row['instance'].get(key) != value for key, value in expected['instance'].items())):
        raise ProcessSnapshotError('target_identity_mismatch', snapshot)
    return snapshot


def queue_instance_matches(before, after, pids):
    """Require the same named process instance for each explicitly selected role."""
    old = {row['pid']: row for row in before['candidates']}
    new = {row['pid']: row for row in after['candidates']}
    return {pid: bool(old.get(pid, {}).get('instance')) and old[pid] == new.get(pid) for pid in pids}


async def drain_activity(adapter, close_task):
    discarded = 0
    queue_ended = False
    while not close_task.done() and discarded < 4096:
        try:
            async with asyncio.timeout(.02):
                await adapter.read()
            discarded += 1
        except TimeoutError:
            continue
        except Exception as exc:
            if not isinstance(exc, EOFError) and type(exc).__name__ not in ('QueueShutDown', 'QueueShutDownError'):
                raise
            queue_ended = True
            break
    await close_task  # Queue EOF alone does not prove that the close succeeded.
    return discarded, queue_ended


def replay_queue_report(source, host_pid):
    """Reproject bounded typed rows from a previous cleanly stopped diagnostic."""
    import hashlib
    import re

    with source.open('rb') as stream:
        raw = stream.read(MAX_REPLAY_BYTES + 1)
    if len(raw) > MAX_REPLAY_BYTES:
        raise ValueError('Queue replay input exceeds its byte budget')
    report = json.loads(raw)
    if (report.get('format') != 'perfcollectios-activity-emitter-counts-v1' or report.get('status') != 'complete'
            or report.get('activity_stop_integrity') != 'local_cancel_reply_and_queues_drained'
            or report.get('vm', {}).get('error_code') != 0 or report.get('omitted_candidate_rows') != 0):
        raise ValueError('Queue replay requires a clean diagnostic receipt')
    evidence = report['queue_evidence']
    snapshot = report['process_snapshot']
    if snapshot.get('identity_verified') is not True or evidence.get('native_detail_rows_omitted') != 0:
        raise ValueError('Queue replay has incomplete identity or detail coverage')
    hosts = [row for row in snapshot['candidates'] if row.get('pid') == host_pid and row.get('instance')]
    if len(hosts) != 1 or not 1 <= len(evidence['time_mappings']) <= 8 or len(evidence['evidence_rows']) > 4096:
        raise ValueError('Queue replay lacks a bounded host or time mapping')
    projector = QueueEvidence()
    for mapping in evidence['time_mappings']:
        if type(mapping['source_seq']) is not int or not 0 < mapping['source_seq'] <= 4096:
            raise ValueError('Invalid queue mapping sequence')
        projector.mapping(mapping['source_seq'], {'mach_continuous': int(mapping['device_tick']),
                          'numerator': mapping['ns_numerator'], 'denominator': mapping['ns_denominator']})
    prior_ref = (0, 0)
    for row in evidence['evidence_rows']:
        if row.get('event') != 'ImageQueueInsert' or row.get('pid') != host_pid:
            continue
        ordinal = row['source_seq'], row['native_row']
        if (not all(type(value) is int and value > 0 for value in ordinal) or ordinal <= prior_ref or
                not 0 <= int(row['native_tick']) < 2**64 or
                not re.fullmatch(r'(?:[0-9a-f]{2}){1,16}', row['scope_hex']) or
                not re.fullmatch(r'(?:[0-9a-f]{2}){1,16}', row['identifier_hex']) or
                not re.fullmatch(r'[0-9a-f]{64}', row['source_payload_sha256']) or
                type(row['fields']['sampleGeneration']) is not int or not 0 <= row['fields']['sampleGeneration'] < 2**32):
            raise ValueError('Invalid selected enqueue evidence')
        prior_ref = ordinal
        projector.rows.append(row)
    hits = report['candidate_hits']
    expected = sum(hit['count'] for hit in hits if hit['pid'] == host_pid and hit['event'] == 'ImageQueueInsert'
                   and hit['table'] == 'os-signpost')
    return {'format': 'perfcollectios-host-queue-replay-v1', 'status': 'complete',
            'device_commands': False, 'source_report_sha256': hashlib.sha256(raw).hexdigest(),
            'host_enqueue_windows': projector.insert_windows(hosts[0], expected)}


async def capture(serial, target, pids, names, expected, queue_roles=None, *, object_inventory=False, process_phase=None):
    from perfcollectios import activity_frame_probe as probe
    from perfcollectios.continuous_capture import configure_wire
    from perfcollectios.continuous_sources import TapSource
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.frame_trace_source import bounded
    from perfcollectios.rsd_route import validate_rsd, version_route
    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
    from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo

    report = {'format': 'perfcollectios-activity-emitter-counts-v1', 'status': 'failed',
              'target_pid': target, 'candidate_pids': pids, 'sample_s': {'outside': 7, 'running': 5, 'reentered': 7}.get(process_phase, DURATION_S),
              'wire_limit_bytes': WIRE_LIMIT, 'data_limit_bytes': DATA_LIMIT, 'row_limit': ROW_LIMIT,
              'sample_scope': 'observed_prefix_of_one_all_process_Activity_tap',
              'attribution_usable': False, 'raw_retained': False, 'cleanup': {}}
    stack = []
    unsettled = []
    adapter = None
    evidence = inventory = sysmon_task = None
    stage = 'preflight'
    try:
        probe.verify_sdk_contract()
        with AuditDecoder(target, pids) as decoder:
            sdk = PmdDvtSDK()
            sdk.budget.enable_stream()

            async def call(coro, name, timeout=6):
                return await bounded(sdk.budget.guard(coro), timeout, stage=name, unsettled=unsettled)

            async def close_call(coro, name, timeout=2):
                return await bounded(coro, timeout, stage=name, unsettled=unsettled)

            try:
                stage = 'usb'
                client = await call(sdk.connect(serial=serial, connection_type='USB', autopair=False,
                                                pair_timeout=0), stage)
                stack.append(('lockdown', client.close))
                if client.udid != serial or client.paired is not True or \
                        getattr(getattr(client.service, 'mux_device', None), 'connection_type', None) != 'USB':
                    raise ValueError('Existing trusted USB identity required')
                stage = 'developer_mode'
                if await call(client.get_developer_mode_status(), stage) is not True:
                    raise ValueError('Developer mode required')
                provider = client
                if version_route(client.all_values, 'auto')['route'] == 'windows_usb_rsd_coredevice':
                    stage = 'rsd'
                    owner = sdk.rsd_owner(client)
                    stack.append(('rsd', owner.aclose))
                    provider = await call(owner.aopen(), stage)
                    validate_rsd(provider, serial, client.all_values)
                stage = 'dvt'
                dvt = sdk.dvt(provider)
                stack.append(('dvt', dvt.close))
                await call(dvt.connect(), stage)
                configure_wire(sdk, {'limits': {'max_wire_bytes': WIRE_LIMIT, 'max_wire_fragments': 65536}},
                               connection=dvt.dtx)
                stage = 'process_refresh'
                info = DeviceInfo(dvt)
                stack.append(('device_info', info.close))
                await call(info.connect(), stage, 2)
                rows = await call(info.service.running_processes(), stage, 2)
                observed = time.perf_counter_ns()
                if process_phase:
                    if __package__:
                        from ._miniapp_phase_sysmon import phase_processes, sample_phase_sysmon
                    else:
                        from _miniapp_phase_sysmon import phase_processes, sample_phase_sysmon
                    phase_before = phase_processes(rows)
                    pids = list(dict.fromkeys([*pids, *(item['pid'] for item in phase_before)]))
                    report['scene_phase'] = {'label': process_phase, 'processes_before': phase_before,
                                             'before_host_perf_ns': observed, 'before_catalog_rows': len(rows),
                                             'candidate_filter': 'wechat_bundle_app_root_or_name_path_hint'}
                try:
                    snapshot = refresh_candidates(rows, target, pids, names, expected)
                except ProcessSnapshotError as exc:
                    if exc.snapshot is not None:
                        report['process_snapshot'] = {**exc.snapshot, 'source': 'DeviceInfo.runningProcesses',
                            'host_observed_perf_ns': observed, 'identity_verified': False}
                    raise
                finally:
                    del rows
                report['process_snapshot'] = {**snapshot, 'source': 'DeviceInfo.runningProcesses',
                    'host_observed_perf_ns': observed, 'identity_verified': True}
                report['candidate_pids'] = [row['pid'] for row in snapshot['candidates']]
                decoder.select_candidates(report['candidate_pids'])
                if queue_roles is not None:
                    by_pid = {row['pid']: row for row in snapshot['candidates']}
                    if any(not by_pid.get(pid, {}).get('instance') or by_pid[pid]['name'] != name
                           for pid, name in queue_roles):
                        raise ProcessSnapshotError('queue_role_identity_mismatch')
                    evidence = QueueEvidence()
                    decoder.enable_queue_evidence(queue_roles[0][0], queue_roles[1][0], evidence.accept)
                if object_inventory or process_phase:
                    if __package__:
                        from ._miniapp_object_inventory import ObjectInventory
                    else:
                        from _miniapp_object_inventory import ObjectInventory
                    inventory = ObjectInventory(report['candidate_pids'], frame_stats_only=not object_inventory)
                stage = 'tap_start'
                adapter = TapSource(dvt, 'app_frames', read_gate_wait_s=.25)
                await call(adapter.start(), stage)
                stage = 'sample'
                loop = asyncio.get_running_loop()
                until = loop.time() + report['sample_s']
                if process_phase:
                    report['scene_phase']['activity_start_host_perf_ns'] = time.perf_counter_ns()
                    sysmon_task = asyncio.create_task(sample_phase_sysmon(dvt, until, phase_before, call, close_call, drain_activity))
                data_count = 0
                for seq in range(1, 4097):
                    if loop.time() >= until:
                        break
                    window = asyncio.timeout_at(until)
                    try:
                        async with window:
                            kind, payload, _observed = await adapter.read()
                    except TimeoutError:
                        if not window.expired():
                            raise
                        break
                    if kind == 'data':
                        if payload.startswith(b'bplist') and evidence is not None:
                            values = _parse_time_mapping(payload)
                            if values is not None:
                                evidence.mapping(seq, probe._time_mapping_from_raw(values))
                        else:
                            if evidence is not None:
                                evidence.payload(seq, payload)
                            decoder.feed(payload, seq)
                            if inventory is not None:
                                inventory.observe(payload, seq)
                        data_count += 1
                    elif kind == 'plist' and evidence is not None:
                        evidence.mapping(seq, probe._time_mapping_from_decoded(payload))
                else:
                    raise ValueError('Diagnostic message limit')
                report.update(status='complete' if data_count else 'no_data', data_messages=data_count)
            finally:
                if sysmon_task is not None:
                    report['scene_phase']['activity_end_host_perf_ns'] = time.perf_counter_ns()
                report.update(decoder.summary())
                if inventory is not None:
                    try:
                        report['object_inventory'] = inventory.project()
                    finally:
                        inventory.close()
                if evidence is not None:
                    report['queue_evidence'] = {**evidence.summary(), 'native_detail_rows': decoder.counts.detail_rows,
                        'native_detail_rows_omitted': decoder.counts.detail_omitted}
                if adapter is not None:
                    close_task = asyncio.create_task(close_call(adapter.stop_receiving(), 'tap_stop'))
                    try:
                        # Keep draining the bounded SDK queues while the owned
                        # cancel fence waits; these messages are outside the sample.
                        discarded, queue_ended = await drain_activity(adapter, close_task)
                        report['stop_discarded_messages'] = discarded
                        report['stop_queue_ended'] = queue_ended
                        report['cleanup']['activity'] = 'local_call_returned'
                    except Exception as exc:
                        report['cleanup']['activity'] = type(exc).__name__
                    finally:
                        await asyncio.gather(close_task, return_exceptions=True)
                        try:
                            termination = adapter.cleanup()
                            if termination and termination.get('source_error'):
                                report['source_error_seen'] = True
                            if termination:
                                report['activity_stop_integrity'] = (termination.get('integrity') or {}).get('status')
                        except Exception as exc:
                            report['cleanup']['activity_observer'] = type(exc).__name__
                if sysmon_task is not None:
                    try:
                        report['scene_phase']['sysmon'] = await asyncio.wait_for(sysmon_task, 3)
                    except Exception as exc:
                        report['scene_phase']['sysmon'] = {'status': 'partial', 'error': type(exc).__name__}
                if evidence is not None and report['status'] == 'complete':
                    role_pids = {target, *(pid for pid, _ in queue_roles)}
                    try:
                        rows = await call(info.service.running_processes(), 'queue_process_refresh_after', 2)
                        if process_phase:
                            report['scene_phase']['processes_after'] = phase_processes(rows)
                            report['scene_phase']['after_host_perf_ns'] = time.perf_counter_ns()
                            report['scene_phase']['after_catalog_rows'] = len(rows)
                        after = refresh_candidates(rows, target, role_pids, (), expected)
                        matches = queue_instance_matches(snapshot, after, sorted(role_pids))
                        report['queue_identity_after'] = {'matches_by_pid': matches,
                            'host_observed_perf_ns': time.perf_counter_ns(), 'all_match': all(matches.values())}
                    except Exception as exc:
                        report['queue_identity_after'] = {'all_match': False,
                            'error_code': getattr(exc, 'code', type(exc).__name__)}
                    if not report['queue_identity_after']['all_match']:
                        report['status'] = 'incomplete'
                for name, close in reversed(stack):
                    try:
                        await close_call(close(), name + '_close')
                        report['cleanup'][name] = 'local_call_returned'
                    except Exception as exc:
                        report['cleanup'][name] = type(exc).__name__
                report['unsettled_sdk_call'] = bool(unsettled)
                if process_phase:
                    budget = sdk.budget.snapshot()
                    report['scene_phase_wire'] = {k: budget[k] for k in
                                                  ('wire_bytes', 'fragments', 'budget_error', 'budget_rejection')}
                if report['status'] == 'complete' and (unsettled or report.get('source_error_seen') or
                        report.get('activity_stop_integrity') != 'local_cancel_reply_and_queues_drained' or
                        any(value != 'local_call_returned' for value in report['cleanup'].values())):
                    report['status'] = 'incomplete'
                if evidence is not None and report['status'] == 'complete':
                    host = by_pid[queue_roles[0][0]]
                    expected_rows = sum(hit['count'] for hit in report['candidate_hits'] if
                                        hit['pid'] == host['pid'] and hit['event'] == 'ImageQueueInsert'
                                        and hit['table'] == 'os-signpost')
                    if not (decoder.counts.omitted_candidate_rows or decoder.counts.detail_omitted):
                        report['queue_evidence']['host_enqueue_windows'] = evidence.insert_windows(host, expected_rows)
    except Exception as exc:
        report.update(status='failed', error_type=type(exc).__name__, error_stage=stage,
                      error_code=getattr(exc, 'code', None))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--replay-queue-evidence', type=Path, help='Offline replay of a clean queue diagnostic JSON')
    parser.add_argument('--allow-all-process', action='store_true')
    parser.add_argument('--process-phase', choices=('running', 'outside', 'reentered'),
                        help='Capture one manually labeled scene phase with shared Activity/Sysmon')
    parser.add_argument('--object-inventory', action='store_true',
                        help='Inspect bounded candidate object metadata from the same Activity DATA')
    parser.add_argument('--device')
    parser.add_argument('--target-pid', type=int)
    parser.add_argument('--candidate-pid', type=int, action='append', default=[])
    parser.add_argument('--candidate-name', action='append', default=[])
    parser.add_argument('--expected-target-name')
    parser.add_argument('--expected-target-path')
    parser.add_argument('--expected-target-unique-id', type=int)
    parser.add_argument('--expected-target-start-tick', type=int)
    parser.add_argument('--expected-target-start-date', type=float, help='Raw Cocoa NSDate seconds from discovery')
    parser.add_argument('--queue-host-pid', type=int, help='Enable selected ImageQueueInsert evidence for this PID')
    parser.add_argument('--queue-system-pid', type=int, help='Select a backboardd PID for Sample/FrameUpdate')
    parser.add_argument('--queue-host-name', default='WeChat')
    parser.add_argument('--queue-system-name', default='backboardd')
    parser.add_argument('--output', type=Path, help='New JSON file for the bounded summary')
    parser.add_argument('--_child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.replay_queue_evidence is not None:
        if args.execute or args.output is None or not args.queue_host_pid or args.queue_host_pid < 1:
            parser.error('offline replay requires --queue-host-pid and fresh --output')
        report = replay_queue_report(args.replay_queue_evidence, args.queue_host_pid)
        with args.output.open('x', encoding='utf-8') as out:
            json.dump(report, out, indent=2, allow_nan=False)
            out.write('\n')
        return 0
    if not args.execute:
        print(json.dumps({'status': 'describe_only', 'device_commands': False, 'sample_s': DURATION_S,
                          'data_limit_bytes': DATA_LIMIT, 'row_limit': ROW_LIMIT, 'retained': 'pid_and_event_counts'}))
        return 0
    if (not args.allow_all_process or not args.device or not args.target_pid or args.output is None
            or not args.expected_target_name):
        parser.error('execution requires explicit USB serial, target PID, expected name and fresh --output')
    instance = {key: value for key, value in (
        ('uniqueID', args.expected_target_unique_id), ('startAbsTime', args.expected_target_start_tick),
        ('startDate_cocoa_seconds', args.expected_target_start_date)) if value is not None}
    if not instance or any(value <= 0 or (type(value) is float and not math.isfinite(value))
                           or value >= 2**64 for value in instance.values()):
        parser.error('at least one valid expected target instance field is required')
    if len(args.candidate_name) > MAX_CANDIDATES or any(not 0 < len(name) <= 160 for name in args.candidate_name):
        parser.error('at most 16 candidate names, each at most 160 characters')
    if len(args.expected_target_name) > 160 or len(args.expected_target_path or '') > 512:
        parser.error('expected target name or path too long')
    expected = {'name': args.expected_target_name, 'path': args.expected_target_path, 'instance': instance}
    queue_roles = None
    if args.queue_host_pid is not None or args.queue_system_pid is not None:
        if (not args.queue_host_pid or not args.queue_system_pid or args.queue_host_pid == args.queue_system_pid
                or any(not 0 < len(name) <= 160 for name in (args.queue_host_name, args.queue_system_name))):
            parser.error('queue evidence requires distinct host and system PIDs and valid expected role names')
        queue_roles = ((args.queue_host_pid, args.queue_host_name), (args.queue_system_pid, args.queue_system_name))
    if args.process_phase and queue_roles is None:
        parser.error('a scene phase requires host and system queue roles')
    pids = list(dict.fromkeys([args.target_pid, *args.candidate_pid, *(pid for pid, _ in queue_roles or ())]))
    if len(pids) > MAX_CANDIDATES or any(not 0 < pid < 2**31 for pid in pids):
        parser.error('at most 16 positive int32 PIDs')
    if args._child:
        logging.disable(logging.CRITICAL)
        print(json.dumps(asyncio.run(capture(args.device, args.target_pid, pids,
                                            set(args.candidate_name), expected, queue_roles,
                                            object_inventory=args.object_inventory,
                                            process_phase=args.process_phase)), allow_nan=False))
        return 0
    with args.output.open('x', encoding='utf-8') as out:
        try:
            result = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()),
                                     *(sys.argv[1:] if argv is None else argv), '--_child'],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=HARD_TIMEOUT_S,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), check=True)
            report = json.loads(result.stdout)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            report = {'status': 'failed', 'error_type': type(exc).__name__, 'cleanup': 'unknown'}
        out.write(json.dumps(report, allow_nan=False, indent=2) + '\n')
        out.flush()
        os.fsync(out.fileno())
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
