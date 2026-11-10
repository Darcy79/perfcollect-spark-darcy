"""Replay or briefly observe the py-ios-device KDebug display candidate on Windows."""
import argparse
import asyncio
from collections import Counter
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from perfcollectios.frame_jank import CandidateCadence, PERFDOG_PUBLIC, THIRD_PARTY
from perfcollectios.frame_trace_decode import DecodeLimits, extract_timebase
from perfcollectios.frame_trace_messages import CoreProfileV2Stream, MessageLimits
from perfcollectios.frame_trace_source import bounded, parse_codes, Limits, SDKMetadata, SDKRawTap
from perfcollectios.window_fps_p95 import p95_instantaneous_fps
from tools.analyze_frame_trace import _chunks, _json, _verify_chunk_bytes, _verify_files
from tools._frame_attribution_probe import ActivityWitness, IdentityEvidence, audit_paired_capture
from tools.probe_frame_trace import FileStopEvent, run_owned_process, write_json

FORMAT = 'perfcollectios-kdebug-display-candidate-v1'
EVENT = 0x31800318
FILTERS = frozenset((0x31800000, 0x07000000, 0x07010000, 0x07020000))
UPSTREAM_KDF2 = (0x25990000, 0x31B00000, 0x31800108)
WINDOW_S = 8
MAX_BYTES = 16 << 20
MAX_MESSAGE = 4 << 20
MAX_MESSAGES = 384
MAX_EVENTS = 260_000
MAX_TICKS = 4096
MAX_LOSS_EXAMPLES = 8


class Candidates:
    def __init__(self, timebase, pid):
        self.timebase = timebase
        self.pid = pid
        self.events = []
        self.loss_examples = []
        self.windows = []
        self.deltas = []
        self.last_tick = None
        self.begin_tick = None
        self.emitter = None
        self.segment = 0
        self.width = (1_000_000_000 * timebase[1] + timebase[0] - 1) // timebase[0]
        self.counts = Counter()
        self.formulas = {name: CandidateCadence(timebase, formula=name)
                         for name in (THIRD_PARTY, PERFDOG_PUBLIC)}

    def break_sequence(self):
        self.counts['abandoned_intervals'] += len(self.deltas)
        self.deltas.clear()
        self.last_tick = None
        self.begin_tick = None
        self.segment += 1
        for counter in self.formulas.values():
            counter.break_sequence()
            counter.take_window()

    def seal_window(self):
        formulas = {name: counter.take_window() for name, counter in self.formulas.items()}
        if not self.deltas:
            return
        numer, denom = self.timebase
        fps, selected = p95_instantaneous_fps(self.deltas, numer, denom)
        rank = (95 * len(self.deltas) + 99) // 100
        duration_ticks = sorted(self.deltas)[rank - 1]
        self.windows.append({'segment': self.segment, 'begin_tick': str(self.begin_tick),
                             'end_tick_exclusive': str(self.begin_tick + self.width),
                             'intervals': len(self.deltas), 'candidate_p95_instantaneous_fps': fps,
                             'candidate_frame_time_p95_ms': duration_ticks * numer / (1_000_000 * denom),
                             'p95_instantaneous_fps_delta_ticks': selected, 'frame_time_p95_delta_ticks': duration_ticks,
                             'candidate_fps': len(self.deltas) * 1_000_000_000 * denom / (self.width * numer),
                             'jank_formulas': formulas})
        self.deltas.clear()

    def offer(self, event):
        if event['loss_notification']:
            self.counts['loss_notifications'] += 1
            if len(self.loss_examples) < MAX_LOSS_EXAMPLES:
                raw = event.get('raw', {})
                self.loss_examples.append({
                    'record_seq': event['record_seq'], 'tick': str(event['native_ticks']),
                    'tid': str(event['tid']), 'raw_cpuid': event['raw_cpuid'],
                    'qualifier': event['function_qualifier'],
                    'raw_args': [str(value) for value in event.get('args', ())],
                    'record_sha256': raw.get('sha256'),
                })
            self.break_sequence()
        if event['eventid'] != EVENT:
            return
        if len(self.events) >= MAX_TICKS:
            raise ValueError('candidate_tick_limit')
        tick = event['native_ticks']
        observed_pid = event['pid']
        self.counts['threadmap_target' if self.pid is not None and observed_pid == self.pid else
                    'threadmap_other' if observed_pid is not None else 'threadmap_unknown'] += 1
        emitter = (event['tid'], observed_pid)
        if self.emitter is not None and emitter != self.emitter:
            self.counts['emitter_changes'] += 1
            self.break_sequence()
        self.emitter = emitter
        self.events.append({'tick': str(tick), 'tid': str(event['tid']), 'threadmap_pid': observed_pid,
                            'qualifier': event['function_qualifier'], 'raw_cpuid': event['raw_cpuid'],
                            'record_seq': event['record_seq'], 'segment': self.segment,
                            'raw_args': [str(value) for value in event.get('args', ())],
                            'host_received_monotonic_ns': event.get('host_received_monotonic_ns')})
        if 'host_received_perf_ns' in event:
            self.events[-1]['host_received_perf_ns'] = event['host_received_perf_ns']
        delta = None if self.last_tick is None else tick - self.last_tick
        if delta is not None:
            if delta < 0:
                self.counts['tick_regressions'] += 1
                self.break_sequence()
                delta = None
            elif delta == 0:
                self.counts['equal_ticks'] += 1
                return
        if self.begin_tick is None:
            self.begin_tick = tick
        elif tick >= self.begin_tick + self.width:
            self.seal_window()
            steps = (tick - self.begin_tick) // self.width
            self.counts['empty_windows_skipped'] += steps - 1
            self.begin_tick += steps * self.width
        if delta is not None:
            self.deltas.append(delta)
        self.last_tick = tick
        self.events[-1]['segment'] = self.segment
        for counter in self.formulas.values():
            counter.offer(tick)

    def project(self):
        return {'scope': 'global_kdebug_candidate', 'eventid': f'0x{EVENT:08x}',
                'app_metrics_eligible': False, 'presentation_verified': False,
                'target_pid': self.pid, 'counts': dict(self.counts), 'events': self.events,
                'windows': self.windows, 'trailing_intervals': len(self.deltas),
                'window_policy': 'fixed_1s_half_open_interval_owned_by_later_tick_no_tail_flush',
                'loss_coverage': 'unknown', 'loss_notification_examples': self.loss_examples, 'timebase_ns_per_tick': list(self.timebase)}


def stream(time_config, *, live=False):
    options = {}
    if live:
        options.update(decode_limits=DecodeLimits(total_bytes=MAX_BYTES, feed_bytes=MAX_MESSAGE, events=MAX_EVENTS),
                       limits=MessageLimits(message_bytes=MAX_MESSAGE, total_bytes=MAX_BYTES, messages=MAX_MESSAGES))
    return CoreProfileV2Stream(time_config=time_config, **options)


def feed(messages, cadence, block, ref, identity=None):
    if identity is not None:
        identity.observe_message(block, ref)
    rows = messages.iter_message(block, ref)
    try:
        for row in rows:
            if identity is not None:
                identity.observe(row)
            if 'host_received_perf_ns' in ref:
                row['host_received_perf_ns'] = ref['host_received_perf_ns']
            cadence.offer(row)
    finally:
        rows.close()


def finish(messages, cadence, result, identity=None):
    try:
        terminal = messages.finish()
        result['decoder'] = {key: terminal[key] for key in ('status', 'received_bytes', 'decoded_events', 'threadmap_entries', 'pending_bytes')}
    except Exception as exc:
        result['decoder'] = {'status': 'incomplete', 'code': getattr(exc, 'code', type(exc).__name__)}
    stats = messages.summary()
    result['messages'] = {key: stats[key] for key in ('messages', 'physical_bytes', 'logical_kdebug_bytes', 'classifications')}
    result['messages']['unsupported_embedded_streams'] = len(stats['unsupported_embedded_streams'])
    result['candidate'] = cadence.project()
    if identity is not None:
        result['identity_witness'] = identity.project(cadence.events)
    result['capabilities'] = {
        'A_individual_ticks': {'source': 'primary_kdebug_v2_0x31800318', 'observed': bool(cadence.events),
                               'can_compute': 'candidate_event_intervals' if cadence.events else None,
                               'target_presentation': 'unverified'},
        'B_aggregate_windows': {'source': 'Activity.PresentedFrameStats', 'can_compute': 'count_rate_only',
                                'sampled_by_this_probe': False},
        'C_unconfirmed_layout': {'source': 'embedded_CoreProfile_or_unverified_aggregate_fields',
                                 'embedded_streams_seen': len(stats['unsupported_embedded_streams']),
                                 'can_compute': None}}


def base_result(mode):
    return {'format': FORMAT, 'mode': mode, 'raw_trace_written': False, 'status': 'failed',
            'upstream_reference_config': {'kdf2': list(UPSTREAM_KDF2), 'rp': 10, 'ur': 500, 'tk': 3},
            'candidate_eventid': EVENT, 'app_metrics_eligible': False}


def candidate_names(codes):
    return [row['name'] for row in codes['entries'] if int(row['debugid_hex'], 16) & ~3 == EVENT][:4]


def replay(directory, system_pid=None):
    manifest = _json(directory / 'manifest.json')
    _verify_files(directory, manifest)
    chunks = _chunks(directory / 'chunks.jsonl')
    _verify_chunk_bytes(directory, chunks)
    time_config = _json(directory / 'time-config.json')
    timebase = extract_timebase(time_config)
    if timebase is None:
        raise ValueError('Recorded mach timebase unavailable')
    result = base_result('archive_replay')
    result['source'] = {key: manifest.get(key) for key in ('execution', 'status', 'complete', 'truncated', 'event_loss')}
    result['source']['filter_values'] = [item['value'] for item in manifest.get('filters', [])]
    result['trace_code_names'] = candidate_names(_json(directory / 'trace-codes.json'))
    cadence = Candidates(timebase, manifest.get('target', {}).get('pid'))
    identity = IdentityEvidence(cadence.pid, system_pid)
    messages = stream(time_config)
    try:
        with (directory / 'trace.bin').open('rb') as raw:
            for ref in chunks:
                feed(messages, cadence, raw.read(ref['length']), ref, identity)
    except Exception as exc:
        result['read_error'] = getattr(exc, 'code', type(exc).__name__)
    finish(messages, cadence, result, identity)
    result['status'] = ('complete' if result['decoder']['status'] == 'complete' and manifest.get('complete') is True
                        and 'read_error' not in result else 'partial')
    return result


async def close_kdebug_tap(tap, receipt):
    # SDKRawTap sends stop without a reply. Its DtxService wrapper close is a no-op.
    receipt.update(stop_expects_reply=False, cancel_returned=False, remote_tail='unknown')
    channel = getattr(tap.service, '_channel', None)
    try:
        await tap.close()
        receipt['sdk_stop_returned'] = tap.service is not None
    except Exception as exc:
        receipt['sdk_stop_error'] = getattr(exc, 'code', type(exc).__name__)
        raise
    finally:
        if channel is not None:
            receipt['before_cancel'] = {
                'service_queue_entries': tap.service.messages.qsize(),
                'channel_queue_entries': channel._queue.qsize(),
                'pending_handlers': sum(not task.done() for task in channel._pending_tasks),
                'channel_already_closed': channel._closed,
            }
            try:
                if not channel._closed:
                    # SDK removes the local channel before sending the control RPC.
                    await channel._connection.cancel_channel(channel)
                    receipt['cancel_returned'] = True
            finally:
                receipt['local_channel_closed'] = channel._closed


async def device_capture(args):
    from perfcollectios.dtx_api import PmdDvtSDK
    from perfcollectios.dtx_budget import configure_dtx_capacity
    from perfcollectios.rsd_route import validate_rsd, version_route
    from tools._dvt_network_path import _instance
    from pymobiledevice3.dtx.ns_types import NSDate

    sdk = PmdDvtSDK()
    sdk.budget.capacity = replace(sdk.budget.capacity, message=MAX_MESSAGE + 65536,
                                  fragment=128 << 10, assembly=8 << 20)
    configure_dtx_capacity(sdk.dtx_bindings, sdk.budget)
    sdk.budget.enable_stream()
    wire_limit = (32 if args.with_activity else 24) << 20
    def charge(size):
        sdk.budget.fragments += 1
        sdk.budget.wire_bytes += size
        if sdk.budget.wire_bytes > wire_limit or sdk.budget.fragments > 8192:
            raise sdk.budget.reject('Standalone display DTX budget exceeded')
    sdk.budget.charge = charge
    owners, unsettled = [], []
    result = base_result('device_capture')
    result.update(filters=sorted(FILTERS), cleanup=[], target={'pid': args.pid},
                  end_reason='not_started', tail_integrity='unknown', wire_bytes_limit=wire_limit)
    result['target']['app_id'] = args.app
    stop = FileStopEvent(args.output / 'stop.requested')
    stage = 'setup'
    messages = cadence = None
    activity = activity_task = tap = None
    identity = IdentityEvidence(args.pid, args.system_pid)

    async def call(coro, name, timeout=3):
        nonlocal stage
        stage = name
        return await bounded(sdk.budget.guard(coro), timeout, stage=name, unsettled=unsettled)

    async def close(name, callback):
        try:
            await bounded(callback(), 2, stage=name + '_close', unsettled=unsettled)
            result['cleanup'].append({'owner': name, 'status': 'local_call_returned'})
            return True
        except Exception as exc:
            result['cleanup'].append({'owner': name, 'status': 'unconfirmed', 'type': type(exc).__name__})
            return False

    async def snapshot(meta):
        bound = await call(meta.control.process_identifier_for_bundle_identifier(args.app), 'bundle_pid')
        rows = await call(meta.info.service.running_processes(), 'process_snapshot')
        return (type(bound) is int and bound == args.pid,
                _instance(rows, args.pid, args.target_name, NSDate),
                _instance(rows, args.system_pid, args.system_name, NSDate) if args.system_pid else None)

    try:
        client = await call(sdk.connect(serial=args.device, connection_type='USB', autopair=False, pair_timeout=0), 'usb', 4)
        owners.append(('lockdown', client.close))
        mux = getattr(getattr(client, 'service', None), 'mux_device', None)
        if client.udid != args.device or client.paired is not True or getattr(mux, 'connection_type', None) != 'USB':
            raise ValueError('Paired USB identity required')
        if await call(client.get_developer_mode_status(), 'developer_mode') is not True:
            raise ValueError('Developer Mode required')
        provider = client
        if version_route(client.all_values, 'auto')['route'] == 'windows_usb_rsd_coredevice':
            owner = sdk.rsd_owner(client)
            owners.append(('rsd', owner.aclose))
            provider = await call(owner.aopen(), 'rsd', 6)
            validate_rsd(provider, args.device, client.all_values)
        dvt = sdk.dvt(provider)
        dvt._perfcollect_frame_budget = sdk.budget
        owners.append(('dvt', dvt.close))
        await call(dvt.connect(), 'dvt_open')
        meta = SDKMetadata(dvt, app_id=args.app, pid=args.pid)
        owners.append(('metadata', meta.close))
        await call(meta.open(), 'metadata_open')
        before = await snapshot(meta)
        result['target'].update(bundle_pid_before=before[0], instance_before_available=before[1] is not None)
        if not before[0] or before[1] is None or (args.with_activity and before[2] is None):
            raise ValueError('Fresh bundle and process-instance match required')
        result['target']['instance_sha256'] = hashlib.sha256(json.dumps(before[1], sort_keys=True).encode()).hexdigest()
        if args.system_pid:
            result['system'] = {'pid': args.system_pid, 'instance_before_available': before[2] is not None,
                                'instance_sha256': hashlib.sha256(json.dumps(before[2], sort_keys=True).encode()).hexdigest()
                                if before[2] else None}
        native_time = await call(meta.time_config(), 'mach_timebase')
        timebase = extract_timebase(native_time)
        if timebase is None:
            raise ValueError('No native mach timebase')
        codes = parse_codes(await call(meta.codes(), 'trace_codes'), Limits())
        result['trace_code_names'] = candidate_names(codes)
        cadence = Candidates(timebase, args.pid)
        messages = stream(native_time, live=True)
        deadline = None
        if args.with_activity:
            stage = 'activity_preflight'
            activity = ActivityWitness(dvt, args.pid, args.system_pid)
            owners.append(('activity', activity.close))
            await call(activity.adapter.start(), 'activity_start')
            deadline = asyncio.get_running_loop().time() + WINDOW_S
            activity_task = asyncio.create_task(activity.collect(deadline, stop))
        tap = SDKRawTap(dvt, native_time, filters=set(FILTERS), sample_callstacks=False)
        async def close_tap():
            await close_kdebug_tap(tap, result.setdefault('kdebug_stop_witness', {}))

        owners.append(('tap', close_tap))
        await call(tap.start(), 'tap_start')
        result['kdebug_started_host_perf_ns'] = time.perf_counter_ns()
        result['tap_config'] = {k: tap.tap._config.get(k) for k in ('rp', 'ur', 'bm')}
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + WINDOW_S
        offset = 0
        for seq in range(MAX_MESSAGES):
            left = deadline - asyncio.get_running_loop().time()
            if stop.is_set() or left <= 0:
                result['end_reason'] = 'stop_requested' if stop.is_set() else 'duration_limit'
                break
            try:
                data = await call(tap.read(), 'tap_read', min(left, 2.5))
            except Exception as exc:
                if getattr(exc, 'code', None) == 'timeout' and asyncio.get_running_loop().time() >= deadline:
                    result['end_reason'] = 'duration_limit'
                    break
                # A timeout before the deadline means no further read is trusted.
                raise
            received_perf_ns = time.perf_counter_ns()
            if type(data) is not bytes:
                result['end_reason'] = 'unexpected_message_type'
                break
            if len(data) > MAX_MESSAGE or offset + len(data) > MAX_BYTES:
                result['end_reason'] = 'data_budget'
                break
            stage = 'decode'
            ref = {'seq': seq, 'offset': offset, 'length': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                   'host_received_monotonic_ns': time.monotonic_ns(), 'host_received_perf_ns': received_perf_ns}
            feed(messages, cadence, data, ref, identity)
            offset += len(data)
        else:
            result['end_reason'] = 'message_limit'
        result['kdebug_reads_ended_host_perf_ns'] = time.perf_counter_ns()
        owners.pop()
        if await close('tap', close_tap):
            after = await snapshot(meta)
            result['target'].update(bundle_pid_after=after[0], instance_matches_after=after[:2] == before[:2])
            if args.system_pid:
                result['system']['instance_matches_after'] = after[2] is not None and after[2] == before[2]
            result['status'] = 'complete' if after == before and result['end_reason'] == 'duration_limit' else 'partial'
    except Exception as exc:
        if 'kdebug_started_host_perf_ns' in result:
            result.setdefault('kdebug_reads_ended_host_perf_ns', time.perf_counter_ns())
        result.update(error={'stage': stage, 'code': getattr(exc, 'code', type(exc).__name__)})
        if cadence and cadence.events:
            result['status'] = 'partial'
    finally:
        if activity_task is not None:
            if not activity_task.done():
                activity.receipt['reason'] = 'activity_reader_cancelled'
                activity_task.cancel()
            await asyncio.wait((activity_task,), timeout=.05)
            if not activity_task.done():
                unsettled.append('activity_reader')
                activity.reader_unsettled = True
                activity_task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            elif not activity_task.cancelled():
                failure = activity_task.exception()
                if failure is not None:
                    activity.receipt.update(reason='activity_task_failed', error_type=type(failure).__name__)
        for name, callback in reversed(owners):
            if not await close(name, callback):
                result['status'] = 'partial' if cadence and cadence.events else 'failed'
        if tap is not None:
            fault = tap.fault.check()
            if fault is not None:
                result['kdebug_transport_fault'] = {'stage': tap.fault.stage,
                                                    'code': getattr(fault, 'code', type(fault).__name__)}
                if result['status'] == 'complete':
                    result['status'] = 'partial'
        if messages is not None:
            finish(messages, cadence, result, identity)
            if result['decoder']['status'] != 'complete' and result['status'] == 'complete':
                result['status'] = 'partial'
        result['unsettled_stages'] = unsettled
        if activity is not None:
            result['activity_witness'] = activity.project()
            audit = audit_paired_capture(result)
            result['object_key_hypotheses'] = audit
            if audit['coverage_blockers'] and result['status'] == 'complete':
                result['status'] = 'partial'
        result['wire_bytes_observed'] = sdk.budget.wire_bytes
        result['capture_truncated_or_incomplete'] = result['status'] != 'complete'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--execute', action='store_true')
    mode.add_argument('--replay', type=Path)
    parser.add_argument('--device')
    parser.add_argument('--app')
    parser.add_argument('--pid', type=int)
    parser.add_argument('--target-name')
    parser.add_argument('--system-pid', type=int, help='Explicit backboardd PID for identity or Activity evidence')
    parser.add_argument('--system-name', default='backboardd')
    parser.add_argument('--with-activity', action='store_true', help='Add a concurrent bounded Activity object witness')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--_child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.execute and args.replay is None:
        print(json.dumps({'status': 'describe_only', 'device_commands': False, 'sample_s': WINDOW_S,
                          'filter_values': sorted(FILTERS), 'eventid': EVENT, 'raw_trace_written': False,
                          'optional_activity_witness': True}))
        return 0
    if args.output is None:
        parser.error('a fresh output path is required')
    if args.system_pid is not None and (not 0 < args.system_pid < 2**31 or args.system_pid == args.pid):
        parser.error('system PID must be valid and distinct from the target')
    if not 0 < len(args.system_name) <= 128 or (args.with_activity and (not args.execute or args.system_pid is None)):
        parser.error('Activity requires execution and a distinct valid system PID and name')
    if args.replay is not None:
        result = replay(args.replay, args.system_pid)
        write_json(args.output, result)
        return 0 if result['status'] in ('complete', 'partial') else 1
    if (not args.device or len(args.device) > 128 or not args.app or len(args.app) > 255 or
            args.pid is None or not 0 < args.pid < 2**31 or not args.target_name or len(args.target_name) > 128):
        parser.error('explicit device, bundle, PID and runningProcesses name required')
    if args._child:
        import logging
        logging.disable(logging.CRITICAL)
        result = asyncio.run(device_capture(args))
        write_json(args.output / 'report.json', result)
        return 0 if result['status'] in ('complete', 'partial') else 1
    args.output.mkdir(exist_ok=False)
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--_child', *sys.argv[1:]]
    code, _ = run_owned_process(command, args.output, timeout=45)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
