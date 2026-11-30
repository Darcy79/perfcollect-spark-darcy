"""Bounded Wi-Fi and cellular observations on a borrowed paired USB session."""
import asyncio
from contextlib import suppress
from dataclasses import asdict, dataclass
import hashlib
from pathlib import Path
import time

from .device_network import ASSOCIATION_SOURCE, SOURCE, wifi_link_state
from .frame_trace_source import _StopRequested, bounded
from . import pcapd_sample
from .temperature_sidecar import _checked_directory, _load, _persist, _read_reference, _regular_reader

DIRECTORY = 'network-state'
POINTS = 'observations.jsonl'
COMMITS = 'commits.jsonl'
REPORT = 'report.json'
FORMAT = 'perfcollectios-network-state-observation-v1'
INTERVAL_S = 10
QUERY_S = 1.5
MAX_POINTS = 2160
POINTS_LIMIT = 2 << 20
COMMITS_LIMIT = 1 << 20
CELLULAR_SOURCE = 'pymobiledevice3.PcapdService.IFT_CELLULAR'
CELLULAR_BASIS = 'cellular_traffic_with_wifi_unassociated'
CELLULAR_RETRY_S = 30
CELLULAR_RETRY_MAX_S = 120
CELLULAR_FRESHNESS_S = 40
CELLULAR_MAX_ATTEMPTS = 120
CELLULAR_WINDOW_S = 2
CELLULAR_PACKET_LIMIT = 32
CELLULAR_FRAME_BYTES = 64 << 10
CELLULAR_FRAMED_BYTES = 256 << 10
FORMAL_CELLULAR_SCAN_PACKETS = 64
FORMAL_CELLULAR_SCAN_BYTES = 1 << 20
NS_PER_S = 1_000_000_000
WIRE_CHECK_S = .125
WIRE_CHECK_COUNT = 3
WIRE_QUIET_BYTES = 64 << 10
RECENT_ATTEMPTS = 3
CELLULAR_BUDGET_REASONS = {'packet_budget': 'cellular_probe_packet_limit',
                          'framed_byte_budget': 'cellular_probe_framed_byte_limit',
                          'scan_packet_budget': 'cellular_probe_scan_packet_limit',
                          'frame_size_rejected': 'cellular_probe_frame_size_limit'}
WIFI_ACTIVE = ('wifi_link_active', 'wifi_associated')
WIFI_INACTIVE = ('wifi_link_inactive', 'wifi_not_associated')


@dataclass(frozen=True)
class Cursor:
    commit_offset: int = 0
    point_offset: int = 0
    next_seq: int = 0
    last_attempt_perf_ns: int = -1


def descriptor(status):
    return {'status': status, 'scope': 'device', 'interval_s': INTERVAL_S,
            'cellular_min_retry_s': CELLULAR_RETRY_S, 'cellular_freshness_s': CELLULAR_FRESHNESS_S,
            'relative_to': 'continuous_parent', 'directory': DIRECTORY,
            'points_file': POINTS, 'commits_file': COMMITS, 'report_file': REPORT}


def paired_usb(client, serial):
    mux = getattr(getattr(client, 'service', None), 'mux_device', None)
    return (getattr(client, 'paired', False) is True and getattr(client, 'udid', None) == serial and
            getattr(mux, 'connection_type', None) == 'USB')


class SessionConfirmation:
    """One optional task owned by the capture, with publication gated by target binding."""

    def __init__(self, config, client, factory, *, output):
        self.task = None
        self.result = descriptor('no_owned_paired_usb')
        self.scheduled_host_perf_ns = None
        self.stop = asyncio.Event()
        self.publish = asyncio.get_running_loop().create_future()
        transport = config['transport']
        if config.get('synthetic') is True or transport['kind'] != 'usb' or not paired_usb(client, transport['serial']):
            return
        self.result = descriptor('not_started')
        self.scheduled_host_perf_ns = time.perf_counter_ns()
        self.task = asyncio.create_task(capture(output, client, factory, self.stop,
                                                once=True, publish=self.publish))

    def allow_publication(self):
        if not self.publish.done():
            self.publish.set_result(True)

    def request_stop(self):
        self.stop.set()
        if not self.publish.done():
            self.publish.set_result(False)

    async def finish(self, deadline):
        task = self.task
        if task is not None:
            self.task = None
            try:
                async with asyncio.timeout_at(deadline):
                    self.result = await task
            except TimeoutError:
                self.result.update(status='stop_budget_exhausted')
            except Exception as exc:
                self.result.update(status='source_failed', error_type=type(exc).__name__)
        return self.result


def _point(seq, started, stamp, wifi=None, *, failure=None, cellular=None):
    result = {'format': FORMAT, 'point_seq': seq, 'scope': 'device', 'state': 'unknown',
              'clock_domain': 'host.perf_counter', 'unit': 'ns',
              'attempt_started_perf_ns': started, 'attempt_finished_perf_ns': stamp,
              'observed_host_perf_ns': None,
              'availability': 'temporarily_unavailable', 'source': SOURCE,
              'basis': 'wifi_link_state_only', 'reason': failure}
    if failure is None:
        linked = wifi['value'] in WIFI_ACTIVE
        result.update(state='wifi' if linked else 'unknown', observed_host_perf_ns=stamp,
                      source=wifi['source'], basis=wifi['semantics'],
                      availability='supported' if linked else 'unknown',
                      reason=None if linked else wifi['value'] or wifi['reason'])
        if cellular is not None and not linked:
            confirmed = cellular == 'cellular_observed'
            result.update(state='cellular' if confirmed else 'unknown',
                          source=CELLULAR_SOURCE, basis=CELLULAR_BASIS,
                          availability='supported' if confirmed else 'unknown',
                          reason=None if confirmed else cellular)
    return result


def _check_cursor(cursor):
    if (type(cursor) is not Cursor or
            any(type(v) is not int or not 0 <= v <= hi for v, hi in (
                (cursor.commit_offset, COMMITS_LIMIT), (cursor.point_offset, POINTS_LIMIT),
                (cursor.next_seq, MAX_POINTS))) or type(cursor.last_attempt_perf_ns) is not int or
            (cursor.next_seq == 0 and cursor != Cursor()) or
            (cursor.next_seq > 0 and (not cursor.commit_offset or not cursor.point_offset or cursor.last_attempt_perf_ns < 0))):
        raise ValueError('Invalid network observation cursor')


def _check_point(point, cursor):
    if type(point) is not dict:
        raise ValueError('Invalid network observation')
    stamp = point.get('attempt_finished_perf_ns')
    started = point.get('attempt_started_perf_ns')
    observed = point.get('observed_host_perf_ns')
    state = point.get('state')
    availability = point.get('availability')
    reason = point.get('reason')
    wifi_source = (point.get('source'), point.get('basis')) in (
        (SOURCE, 'wifi_link_state_only'), (ASSOCIATION_SOURCE, 'wifi_association_only'))
    cellular_source = (point.get('source'), point.get('basis')) == (CELLULAR_SOURCE, CELLULAR_BASIS)
    if (set(point) != {'format', 'point_seq', 'scope', 'state', 'clock_domain', 'unit',
                      'attempt_started_perf_ns', 'attempt_finished_perf_ns', 'observed_host_perf_ns',
                      'availability', 'source', 'basis', 'reason'} or
            point['format'] != FORMAT or type(point['point_seq']) is not int or point['point_seq'] != cursor.next_seq or
            point['scope'] != 'device' or point['clock_domain'] != 'host.perf_counter' or point['unit'] != 'ns' or
            type(stamp) is not int or not cursor.last_attempt_perf_ns < stamp < 2**64 or
            type(started) is not int or not max(0, cursor.last_attempt_perf_ns) <= started <= stamp or
            (observed is not None and (type(observed) is not int or observed != stamp)) or
            not (wifi_source or cellular_source) or (state == 'wifi' and not wifi_source) or
            (state == 'cellular' and not cellular_source) or
            (state, availability) not in (('wifi', 'supported'), ('cellular', 'supported'), ('unknown', 'unknown'),
                                          ('unknown', 'temporarily_unavailable')) or
            (observed is None) != (availability == 'temporarily_unavailable') or
            (reason is not None if state in ('wifi', 'cellular') else type(reason) is not str or not 0 < len(reason) <= 80)):
        raise ValueError('Invalid network observation')
    return stamp


def read_committed_points(directory, cursor=Cursor(), *, through=None):
    """Read at most 64 validated observations; a partial commit tail is retried later."""
    _check_cursor(cursor)
    if through is not None:
        _check_cursor(through)
        if cursor == through:
            return cursor, []
        if cursor.commit_offset >= through.commit_offset:
            raise ValueError('Network observation cursor is beyond the seal')
    try:
        directory = _checked_directory(directory)
        (directory / COMMITS).lstat()
    except FileNotFoundError:
        if cursor != Cursor() or through is not None:
            raise ValueError('Network observation commits disappeared')
        return cursor, []
    rows = []
    with _regular_reader(directory / COMMITS, COMMITS_LIMIT) as commits, \
            _regular_reader(directory / POINTS, POINTS_LIMIT) as points:
        if commits.seek(0, 2) < cursor.commit_offset:
            raise ValueError('Network observation commits shortened')
        commits.seek(cursor.commit_offset)
        for _ in range(64):
            if cursor == through:
                break
            line = commits.readline(1025 if through is None else min(1025, through.commit_offset - cursor.commit_offset))
            if len(line) > 1024:
                raise ValueError('Network observation commit too large')
            if not line.endswith(b'\n'):
                break
            ref = _load(line)
            point = _load(_read_reference(points, ref, POINTS, cursor.point_offset, file_limit=POINTS_LIMIT))
            stamp = _check_point(point, cursor)
            cursor = Cursor(commits.tell(), cursor.point_offset + ref['length'], cursor.next_seq + 1, stamp)
            _check_cursor(cursor)
            if through is not None and (cursor.commit_offset > through.commit_offset or
                                        cursor.point_offset > through.point_offset or cursor.next_seq > through.next_seq):
                raise ValueError('Network observation crosses the seal')
            rows.append(point)
    return cursor, rows


def _seals(directory, cursor):
    seals = {}
    for name, limit, committed in ((POINTS, POINTS_LIMIT, cursor.point_offset),
                                   (COMMITS, COMMITS_LIMIT, cursor.commit_offset)):
        with _regular_reader(directory / name, limit) as stream:
            raw = stream.read(limit + 1)
        if len(raw) != committed:
            raise ValueError('Network observation file has an uncommitted tail')
        seals[name] = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    return seals


def verify_seal(directory):
    try:
        directory = _checked_directory(directory)
        with _regular_reader(directory / REPORT, 4096) as stream:
            report = _load(stream.read(4097))
    except FileNotFoundError:
        return None
    if type(report) is not dict or report.get('format') != 'perfcollectios-network-state-sidecar-v1' or report.get('status') not in (
            'stopped', 'point_limit', 'source_failed'):
        raise ValueError('Invalid network observation seal')
    try:
        limit = Cursor(**report['committed_prefix'])
    except (TypeError, KeyError) as exc:
        raise ValueError('Invalid network observation prefix') from exc
    _check_cursor(limit)
    if report.get('files') != _seals(directory, limit):
        raise ValueError('Network observation seals do not match')
    cursor = Cursor()
    while cursor != limit:
        cursor, rows = read_committed_points(directory, cursor, through=limit)
        if not rows:
            raise ValueError('Network observation prefix is incomplete')
    return report, limit


async def _wait_for_wire_gap(counter, stop):
    if counter is None:
        return {'checks': 0}
    before = counter()
    for checks in range(1, WIRE_CHECK_COUNT + 1):
        try:
            await asyncio.wait_for(stop.wait(), WIRE_CHECK_S)
            return {'checks': checks, 'stop_requested': True}
        except TimeoutError:
            pass
        after = counter()
        delta = max(0, after - before)
        if delta <= WIRE_QUIET_BYTES:
            break
        before = after
    return {'checks': checks, 'last_dvt_wire_delta_bytes': delta, 'quiet_window_seen': delta <= WIRE_QUIET_BYTES}


async def _probe_cellular(client, factory, unsettled, *, stop=None, prioritize=False):
    sample = pcapd_sample.empty_sample(None, window_s=CELLULAR_WINDOW_S,
        packet_limit=FORMAL_CELLULAR_SCAN_PACKETS if prioritize else CELLULAR_PACKET_LIMIT,
        frame_byte_limit=CELLULAR_FRAME_BYTES,
        framed_byte_limit=FORMAL_CELLULAR_SCAN_BYTES if prioritize else CELLULAR_FRAMED_BYTES)
    service = connection = None
    reason = 'cellular_probe_failed'
    stage = 'open'
    try:
        service = (factory or pcapd_sample.preflight())(client)
        await bounded(service.connect(), QUERY_S, stage='network_pcapd_connect', unsettled=unsettled, stop_event=stop)
        connection = service.service
        stage = 'read'
        if stop is not None and stop.is_set():
            raise _StopRequested()
        await bounded(pcapd_sample.collect(connection, sample, stop_at_cellular=True, profile_background=True,
                      candidate_packet_limit=CELLULAR_PACKET_LIMIT if prioritize else None),
                      CELLULAR_WINDOW_S + .25, stage='network_pcapd_read', unsettled=unsettled, stop_event=stop)
        end = sample['end_reason']
        if end == 'cellular_observed':
            reason = end
        elif end in ('window_elapsed', 'window_elapsed_mid_frame'):
            reason = 'cellular_probe_no_evidence'
        elif end in CELLULAR_BUDGET_REASONS:
            reason = CELLULAR_BUDGET_REASONS[end]
    except _StopRequested:
        reason = 'cellular_probe_stopped'
    except Exception as exc:
        sample.update(failed_stage=stage, failure_type=type(exc).__name__)
    finally:
        if service is not None:
            writer = getattr(connection, 'writer', None)
            transport = getattr(writer, 'transport', None)
            socket = getattr(connection, 'socket', None)
            try:
                await bounded(service.close(), 1.25, stage='network_pcapd_close', unsettled=unsettled)
            except (Exception, asyncio.CancelledError) as exc:
                # Keep the local handles before SDK close clears them on cancellation.
                if transport is not None:
                    with suppress(Exception):
                        transport.abort()
                if socket is not None:
                    with suppress(Exception):
                        socket.close()
                reason = 'cellular_probe_close_unconfirmed'
                if isinstance(exc, asyncio.CancelledError):
                    raise
    packet_types = sorted(sample.get('decoded_interface_types', {}).items(),
                          key=lambda pair: (-pair[1], pair[0]))
    details = {key: sample[key] for key in (
        'requested_read_bytes', 'completed_read_bytes', 'frames_decoded', 'invalid_frames', 'end_reason',
        'rejected_frame_length', 'interface_family_counts', 'diagnostic_comm_header_hits', 'failed_stage', 'failure_type',
        'candidate_packet_limit', 'candidate_frames', 'diagnostic_frames_skipped', 'diagnostic_framed_bytes',
        'packet_limit', 'frame_byte_limit', 'framed_byte_limit', 'window_s')
        if key in sample}
    details.update(outcome=reason, interface_type_counts=packet_types[:8],
                   other_interface_type_packets=sum(count for _, count in packet_types[8:]))
    return reason, details


async def capture(output, client, factory, stop, *, cellular_factory=None, wire_counter=None, once=False, publish=None):
    """Confirm once for a formal session, or poll in the isolated diagnostics path."""
    output = Path(output)
    output.mkdir(exist_ok=False)
    cursor = Cursor()
    capture_started = time.perf_counter_ns()
    status = 'stopped'
    cleanup = 'not_opened'
    service = None
    unsettled = []
    cellular_stats = {'attempts': 0, 'requested_read_bytes': 0, 'suppressed_cooldown_polls': 0,
                      'confirmed': 0, 'disabled_reason': None, 'remote_cleanup': 'unverified',
                      'recent_attempts': []}
    next_cellular_attempt = 0
    last_probe_start = 0
    budget_streak = 0
    last_cellular_observed = None
    with (output / POINTS).open('xb') as points, (output / COMMITS).open('xb') as commits:
        async def emit(started, wifi=None, *, failure=None, cellular=None):
            nonlocal cursor, last_cellular_observed
            point = _point(cursor.next_seq, started, time.perf_counter_ns(), wifi, failure=failure, cellular=cellular)
            stamp = _check_point(point, cursor)
            if publish is not None and not await asyncio.shield(publish):
                return
            def persist():
                ref = _persist(points, point, POINTS_LIMIT)['reference']
                _persist(commits, ref, COMMITS_LIMIT)
            await asyncio.to_thread(persist)
            cursor = Cursor(commits.tell(), points.tell(), cursor.next_seq + 1, stamp)
            last_cellular_observed = stamp if point['state'] == 'cellular' else None

        # Prepared capture can be abandoned before the target is bound.
        stop_options = {'stop_event': stop} if publish is not None else {}
        stage = 'connect'
        started = time.perf_counter_ns()
        try:
            if not stop.is_set():
                service = factory(client)
                await bounded(service.connect(), QUERY_S, stage='network_state_connect', unsettled=unsettled, **stop_options)
                while not stop.is_set() and cursor.next_seq < MAX_POINTS:
                    stage = 'read'
                    started = time.perf_counter_ns()
                    reply = await bounded(service.get_wifi(), QUERY_S, stage='network_state_read', unsettled=unsettled, **stop_options)
                    wifi = wifi_link_state(reply, time.perf_counter_ns())
                    del reply
                    cellular = None
                    suppress = False
                    if wifi['value'] in WIFI_ACTIVE:
                        budget_streak = 0
                        next_cellular_attempt = min(next_cellular_attempt, last_probe_start + CELLULAR_RETRY_S * NS_PER_S)
                    if wifi['value'] in WIFI_INACTIVE and not stop.is_set():
                        now = time.perf_counter_ns()
                        if cellular_stats['disabled_reason'] is not None:
                            cellular = 'cellular_probe_disabled'
                        elif cellular_stats['attempts'] >= CELLULAR_MAX_ATTEMPTS:
                            cellular = 'cellular_probe_attempt_limit'
                        elif now < next_cellular_attempt:
                            cellular = 'cellular_probe_cooldown'
                            suppress = (last_cellular_observed is not None and
                                        now - last_cellular_observed < CELLULAR_FRESHNESS_S * NS_PER_S)
                            cellular_stats['suppressed_cooldown_polls'] += int(suppress)
                        else:
                            wire_hint = await _wait_for_wire_gap(wire_counter, stop)
                            if stop.is_set():
                                break
                            probe_start = time.perf_counter_ns()
                            last_probe_start = probe_start
                            cellular_stats['attempts'] += 1
                            cellular, details = await _probe_cellular(client, cellular_factory, unsettled, stop=stop, prioritize=once)
                            recent = cellular_stats['recent_attempts']
                            recent.append({'attempt': cellular_stats['attempts'], 'point_seq': cursor.next_seq,
                                           'start_host_perf_ns': probe_start, 'wire_hint': wire_hint,
                                           'wifi_before': wifi['value'], **details})
                            if len(recent) > RECENT_ATTEMPTS:
                                recent.pop(0)
                            cellular_stats['requested_read_bytes'] += details['requested_read_bytes']
                            if cellular in CELLULAR_BUDGET_REASONS.values():
                                budget_streak = min(budget_streak + 1, 3)
                            else:
                                budget_streak = 0
                            retry_seconds = min(CELLULAR_RETRY_MAX_S, CELLULAR_RETRY_S * (2 ** max(0, budget_streak - 1)))
                            next_cellular_attempt = probe_start + retry_seconds * NS_PER_S
                            if cellular in ('cellular_probe_failed', 'cellular_probe_close_unconfirmed'):
                                cellular_stats['disabled_reason'] = cellular
                            if cellular == 'cellular_observed':
                                if stop.is_set():
                                    cellular = 'cellular_probe_unconfirmed_at_stop'
                                else:
                                    stage = 'wifi_recheck'
                                    reply = await bounded(service.get_wifi(), QUERY_S, stage='network_wifi_recheck',
                                                          unsettled=unsettled, **stop_options)
                                    wifi = wifi_link_state(reply, time.perf_counter_ns())
                                    del reply
                                    if wifi['value'] in WIFI_INACTIVE:
                                        cellular_stats['confirmed'] += 1
                                    else:
                                        cellular = 'cellular_probe_wifi_recheck_inconclusive'
                    stage = 'persist'
                    if not suppress:
                        await emit(started, wifi, cellular=cellular)
                    if once:
                        break
                    if cursor.next_seq == MAX_POINTS:
                        status = 'point_limit'
                        break
                    try:
                        await asyncio.wait_for(stop.wait(), INTERVAL_S)
                    except TimeoutError:
                        pass
        except _StopRequested:
            pass
        except Exception as exc:
            if stage == 'persist':
                raise
            status = 'source_failed'
            timed_out = isinstance(exc, TimeoutError) or getattr(exc, 'code', None) == 'timeout'
            await emit(started, failure=f'{stage}_{"timeout" if timed_out else "failed"}')
        finally:
            if service is not None:
                try:
                    await bounded(service.close(), 1, stage='network_state_close', unsettled=unsettled)
                    cleanup = 'local_call_returned'
                except Exception:
                    cleanup = 'unconfirmed'
                    status = 'source_failed'
    report = {'format': 'perfcollectios-network-state-sidecar-v1', 'status': status, 'interval_s': None if once else INTERVAL_S,
              'cleanup': cleanup, 'unsettled_stages': unsettled, 'committed_prefix': asdict(cursor),
              'files': _seals(output, cursor), 'cellular_probe': cellular_stats,
              'confirmation_policy': 'once_per_session' if once else 'diagnostic_polling',
              'capture_started_host_perf_ns': capture_started}
    temporary = output / (REPORT + '.tmp')
    with temporary.open('xb') as stream:
        _persist(stream, report, 4096)
    temporary.replace(output / REPORT)
    return {**descriptor(status), 'interval_s': None if once else INTERVAL_S,
            'confirmation_policy': 'once_per_session' if once else 'diagnostic_polling',
            'point_count': cursor.next_seq, 'cleanup': cleanup,
            'capture_started_host_perf_ns': capture_started}
