"""Opt-in battery sampling in a child process, independent of the DVT streams."""
import argparse
import asyncio
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import stat
import sys
import sysconfig
import threading
import time

from .temperature_source import TemperatureSource
from .transport import TransportError


DIRECTORY = 'temperature'
POINTS_FILE = 'observations.jsonl'
NATIVE_FILE = 'temperature.native.jsonl'
COMMITS_FILE = 'commits.jsonl'
REPORT_FILE = 'report.json'
INTERVAL_S = 10
MAX_POINTS = 4320
FAST_MAX_POINTS = 2160
FILE_LIMIT = 4 * 1024 * 1024
POINTS_LIMIT = 16 * 1024 * 1024
COMMITS_LIMIT = 1024 * 1024
RECORD_LIMIT = 128 * 1024 + 1
CONNECT_TIMEOUT_S = 4
RSD_CONNECT_TIMEOUT_S = 20
RSD_ROUTE = 'windows_remote_pairing_rsd'
RSD_DIAGNOSTICS_SERVICE = 'com.apple.mobile.diagnostics_relay.shim.remote'
STAGE_TIMEOUT_S = 3
CLOSE_TIMEOUT_S = 2
RSD_CLOSE_TIMEOUT_S = 4
# Grace covers Diagnostics entry (3 s), stage settlement (2 s), normal
# Diagnostics close (2 s) and RSD owner close (4 s), with sealing margin.
# Unsettled cleanup is still a failure and may reach the forced reap path.
STOP_GRACE_S = 12
REAP_GRACE_S = 1
RECOVERY_ALLOWANCE_S = 2
_SDK_SITE_ENV = 'PERFCOLLECT_IOS_TEMPERATURE_SDK_SITE'
_WINDOWS_SITE_BOOTSTRAP = (
    "import os, site\n"
    f"for path in os.environ.pop({_SDK_SITE_ENV!r}).split(os.pathsep):\n"
    "    site.addsitedir(path)\n"
)


def validate_interval(interval_s):
    if type(interval_s) is not int or interval_s not in (2, 10):
        raise ValueError('temperature_interval_s must be 2 or 10')
    return interval_s


def _json_line(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _persist(stream, value, limit=FILE_LIMIT):
    data = _json_line(value)
    offset = stream.tell()
    if offset + len(data) > limit:
        raise OverflowError('Temperature sidecar file limit')
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())
    return {'durable': True, 'reference': {'file': Path(stream.name).name,
            'offset': offset, 'length': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}


@dataclass(frozen=True)
class Cursor:
    commit_offset: int = 0
    point_offset: int = 0
    native_offset: int = 0
    next_seq: int = 0
    last_observed_perf_ns: int | None = None


def _load(data):
    def bad_constant(_value):
        raise ValueError('Nonfinite temperature JSON')
    return json.loads(data, parse_constant=bad_constant)


def _check_cursor(cursor):
    if not isinstance(cursor, Cursor):
        raise ValueError('Invalid temperature cursor')
    for value, limit in ((cursor.commit_offset, COMMITS_LIMIT), (cursor.point_offset, POINTS_LIMIT),
                         (cursor.native_offset, FILE_LIMIT), (cursor.next_seq, MAX_POINTS)):
        if type(value) is not int or not 0 <= value <= limit:
            raise ValueError('Temperature cursor outside bounds')
    stamp = cursor.last_observed_perf_ns
    if (cursor.next_seq == 0 and cursor != Cursor()) or (
            cursor.next_seq > 0 and (not all((cursor.commit_offset, cursor.point_offset, cursor.native_offset))
                                     or type(stamp) is not int or stamp < 0)):
        raise ValueError('Inconsistent temperature cursor')


def _check_path_type(info, predicate):
    if not predicate(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('Symlink, junction or unexpected temperature path type')


def _checked_directory(directory):
    directory = Path(os.path.abspath(directory))
    for part in (*reversed(directory.parents), directory):
        _check_path_type(part.lstat(), stat.S_ISDIR)
    return directory


@contextmanager
def _regular_reader(path, limit):
    before = path.lstat()
    _check_path_type(before, stat.S_ISREG)
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        _check_path_type(opened, stat.S_ISREG)
        if not os.path.samestat(before, opened) or opened.st_size > limit:
            raise ValueError('Temperature file changed or exceeded its budget')
        yield stream


def _read_reference(stream, ref, expected_file, expected_offset, *, file_limit):
    if (not isinstance(ref, dict) or ref.get('file') != expected_file or
            type(ref.get('offset')) is not int or ref['offset'] != expected_offset or
            type(ref.get('length')) is not int or not 0 < ref['length'] <= RECORD_LIMIT or
            expected_offset + ref['length'] > file_limit):
        raise ValueError('Invalid temperature record reference')
    stream.seek(expected_offset)
    data = stream.read(ref['length'])
    if len(data) != ref['length'] or not data.endswith(b'\n') or hashlib.sha256(data).hexdigest() != ref.get('sha256'):
        raise ValueError('Temperature record is missing or has changed')
    return data


def _point_stamp(point, cursor):
    stamp = point.get('host_observed_perf_ns')
    wall = point.get('host_observed_unix_ns')
    metrics = point.get('metrics')
    availability = point.get('availability')
    if type(stamp) is not int or stamp < 0 or (cursor.last_observed_perf_ns is not None and
            stamp <= cursor.last_observed_perf_ns) or type(wall) is not int or wall <= 0 or type(metrics) is not dict:
        raise ValueError('Invalid temperature clock or metrics')
    if availability not in ('supported', 'unsupported', 'temporarily_unavailable', 'unverified',
                            'unknown', 'unknown_sensor', 'ambiguous'):
        raise ValueError('Invalid temperature availability')
    if metrics:
        metric = metrics.get('temperature.battery_c')
        if (set(metrics) != {'temperature.battery_c'} or type(metric) is not dict
                or metric.get('scope') != 'device' or metric.get('unit') != 'c'
                or availability != 'supported'):
            raise ValueError('Invalid temperature metric contract')
        value = metric.get('value')
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError('Invalid temperature value')
    elif availability == 'supported':
        raise ValueError('Supported temperature point has no metric')
    return stamp


def read_committed_points(directory, cursor=Cursor(), *, max_points=64, through=None):
    """Tail a bounded batch for live/history. Call again with the returned cursor."""
    if type(max_points) is not int or not 1 <= max_points <= 64:
        raise ValueError('max_points must be in 1..64')
    _check_cursor(cursor)
    if through is not None:
        _check_cursor(through)
        if through.commit_offset < cursor.commit_offset:
            raise ValueError('Temperature cursor is beyond the sealed prefix')
        if cursor == through:
            return cursor, []
    points = []
    try:
        directory = _checked_directory(directory)
        (directory / COMMITS_FILE).lstat()
    except FileNotFoundError:
        if cursor != Cursor() or through is not None:
            raise ValueError('Temperature commit index disappeared')
        return cursor, points
    with _regular_reader(directory / COMMITS_FILE, COMMITS_LIMIT) as commits, \
            _regular_reader(directory / POINTS_FILE, POINTS_LIMIT) as observed, \
            _regular_reader(directory / NATIVE_FILE, FILE_LIMIT) as raw:
        commits.seek(0, os.SEEK_END)
        if not cursor.commit_offset <= commits.tell() <= COMMITS_LIMIT:
            raise ValueError('Temperature commit index size or cursor mismatch')
        commits.seek(cursor.commit_offset)
        for _ in range(max_points):
            remaining = 1025 if through is None else through.commit_offset - commits.tell()
            if remaining == 0:
                break
            line = commits.readline(min(1025, remaining))
            if len(line) > 1024:
                raise ValueError('Temperature commit entry too large')
            if not line.endswith(b'\n'):
                break  # Ignore a partially written line and retry from the same cursor.
            commit = _load(line)
            if type(commit) is not dict or type(commit.get('point_seq')) is not int or commit['point_seq'] != cursor.next_seq:
                raise ValueError('Temperature commit sequence discontinuity')
            point_ref = commit.get('point_ref')
            point = _load(_read_reference(observed, point_ref, POINTS_FILE, cursor.point_offset, file_limit=POINTS_LIMIT))
            if (type(point) is not dict or point.get('format') != 'perfcollectios-temperature-observation-v1'
                    or type(point.get('point_seq')) is not int or point['point_seq'] != cursor.next_seq):
                raise ValueError('Temperature observation sequence or format mismatch')
            raw_ref = point.get('raw_evidence_ref')
            _read_reference(raw, raw_ref, NATIVE_FILE, cursor.native_offset, file_limit=FILE_LIMIT)
            stamp = _point_stamp(point, cursor)
            cursor = Cursor(commits.tell(), cursor.point_offset + point_ref['length'],
                            cursor.native_offset + raw_ref['length'], cursor.next_seq + 1, stamp)
            _check_cursor(cursor)
            if through is not None and (cursor.next_seq > through.next_seq or
                    cursor.point_offset > through.point_offset or cursor.native_offset > through.native_offset):
                raise ValueError('Temperature point crosses the sealed prefix')
            points.append(point)
    return cursor, points


def _file_seals(directory, prefix):
    result = {}
    for name, committed, limit in ((COMMITS_FILE, prefix.commit_offset, COMMITS_LIMIT),
                                   (POINTS_FILE, prefix.point_offset, POINTS_LIMIT),
                                   (NATIVE_FILE, prefix.native_offset, FILE_LIMIT)):
        try:
            with _regular_reader(directory / name, limit) as stream:
                data = stream.read(limit + 1)
        except FileNotFoundError:
            if committed:
                raise ValueError('Missing committed temperature file')
            result[name] = {'present': False, 'committed_bytes': 0, 'file_bytes': 0,
                            'committed_sha256': None, 'file_sha256': None}
            continue
        if not committed <= len(data) <= limit or (committed and data[committed - 1] != 10):
            raise ValueError('Invalid sealed temperature file size')
        result[name] = {'present': True, 'committed_bytes': committed, 'file_bytes': len(data),
                        'committed_sha256': hashlib.sha256(data[:committed]).hexdigest(),
                        'file_sha256': hashlib.sha256(data).hexdigest()}
    return result


def verify_seal(directory):
    """Return the terminal report and exact replay limit, or None while unsealed."""
    try:
        directory = _checked_directory(directory)
        with _regular_reader(directory / REPORT_FILE, 8192) as stream:
            report = _load(stream.read(8193))
    except FileNotFoundError:
        return None
    if (type(report) is not dict or report.get('format') != 'perfcollectios-temperature-sidecar-v1'
            or report.get('status') not in ('complete', 'stopped', 'failed')):
        raise ValueError('Invalid terminal temperature report')
    try:
        limit = Cursor(**report['committed_prefix'])
    except (KeyError, TypeError) as exc:
        raise ValueError('Invalid terminal temperature prefix') from exc
    _check_cursor(limit)
    seals = _file_seals(directory, limit)
    fast = report.get('interval_s') == 2
    points_limit = POINTS_LIMIT if fast else FILE_LIMIT
    max_points = FAST_MAX_POINTS if fast else MAX_POINTS
    if (report.get('points_file_limit_bytes', FILE_LIMIT) != points_limit or
            report.get('point_limit', MAX_POINTS) != max_points or limit.next_seq > max_points or
            seals[POINTS_FILE]['file_bytes'] > points_limit):
        raise ValueError('Temperature terminal point budget does not match its cadence')
    files = report.get('files')
    if (type(files) is not dict or files != seals or any(
            type(files[name][key]) is not type(value) for name, file in seals.items()
            for key, value in file.items()) or (report['status'] != 'failed' and any(
            file['file_bytes'] != file['committed_bytes'] for file in seals.values()))):
        raise ValueError('Temperature terminal file seals do not match')
    cursor = Cursor()
    counts = {}
    while cursor != limit:
        cursor, batch = read_committed_points(directory, cursor, through=limit)
        if not batch:
            raise ValueError('Temperature terminal prefix is not fully replayable')
        for point in batch:
            availability = point['availability']
            counts[availability] = counts.get(availability, 0) + 1
    recorded = report.get('availability_counts')
    if type(recorded) is not dict or recorded != counts or any(type(n) is not int for n in recorded.values()):
        raise ValueError('Temperature availability counts do not match')
    return report, limit


def _publish_report(output, report, prefix, *, recovery=False):
    report['committed_prefix'] = asdict(prefix)
    report['files'] = _file_seals(output, prefix)
    suffix = '.recovery.tmp' if recovery else '.tmp'
    tmp = output / (REPORT_FILE + suffix)
    with tmp.open('xb') as stream:
        _persist(stream, report, 8192)
    tmp.replace(output / REPORT_FILE)


def _recover_exited_child(output, exit_code, code, *, interval_s=None, transport_kind='usb'):
    """Publish a failed seal for an owned child that the supervisor has reaped."""
    if type(exit_code) is not int:
        return 'exit_unconfirmed'
    try:
        output = _checked_directory(output)
    except FileNotFoundError:
        return 'no_output'
    try:
        (output / REPORT_FILE).lstat()
    except FileNotFoundError:
        pass
    else:
        return 'child_report_present'
    prefix = Cursor()
    counts = {}
    while True:
        prefix, batch = read_committed_points(output, prefix)
        if not batch:
            break
        for point in batch:
            availability = point['availability']
            counts[availability] = counts.get(availability, 0) + 1
    interval_s = INTERVAL_S if interval_s is None else interval_s
    report = {'format': 'perfcollectios-temperature-sidecar-v1', 'status': 'failed',
              'code': code, 'recovered_after_child_exit': True, 'child_exit_code': exit_code,
              'interval_s': interval_s, 'scope': 'device', 'file_limit_bytes': FILE_LIMIT,
              'points_file_limit_bytes': POINTS_LIMIT if interval_s == 2 else FILE_LIMIT,
              'point_limit': FAST_MAX_POINTS if interval_s == 2 else MAX_POINTS,
              'remote_cleanup': 'unknown', 'availability_counts': counts,
              **_route_descriptor(transport_kind)}
    _publish_report(output, report, prefix, recovery=True)
    child_temporary = output / (REPORT_FILE + '.tmp')
    try:
        info = child_temporary.lstat()
    except FileNotFoundError:
        pass
    else:
        _check_path_type(info, stat.S_ISREG)
        if info.st_size > 8192:
            raise ValueError('Unexpected temperature report temporary size')
        child_temporary.unlink()
    return 'failed_seal_recovered'


def _route_descriptor(transport_kind):
    if transport_kind == 'remote_pairing':
        return {'transport_kind': transport_kind, 'route': RSD_ROUTE,
                'service': RSD_DIAGNOSTICS_SERVICE, 'method': 'get_battery'}
    return {}


def _endpoint(serial, transport_kind, endpoint):
    if transport_kind == 'remote_pairing':
        from .remote_pairing import validate_endpoint
        return validate_endpoint(serial, endpoint)
    if transport_kind != 'usb' or endpoint is not None:
        raise TransportError('protocol_error', 'Temperature requires one explicit USB or RemotePairing route')
    return None


class _TemperatureProvider:
    """Own one paired transport and reuse the RSD guard/budget across rebuilds."""

    def __init__(self, serial, endpoint, stop, connect):
        self.serial = serial
        self.endpoint = endpoint
        self.stop = stop
        self.connect = connect
        self.parent = None
        self.resources = []
        self.unsettled = []
        self.close_status = None
        self._rsd_sdk = self._rsd_owner = None

    def remote_pairing_owner(self, serial, endpoint):
        if self._rsd_owner is None:
            self._rsd_owner = self._rsd_sdk.remote_pairing_owner(serial, endpoint)
        return self._rsd_owner

    async def open(self, remaining_s=RSD_CONNECT_TIMEOUT_S):
        from .frame_trace_source import _StopRequested, bounded

        if self.stop.is_set():
            return None
        if self.unsettled:
            raise TransportError('cleanup_failed', 'Temperature provider open is still unsettled')
        try:
            if self.endpoint is not None:
                return await self._open_rsd(remaining_s)
            if self.connect is None:
                from pymobiledevice3.lockdown import create_using_usbmux
                self.connect = create_using_usbmux
            self.parent = await bounded(self.connect(serial=self.serial, connection_type='USB',
                autopair=False, pair_timeout=0), min(CONNECT_TIMEOUT_S, remaining_s),
                stage='temperature_usb_open', unsettled=self.unsettled, stop_event=self.stop)
            usb_device = getattr(getattr(self.parent, 'service', None), 'mux_device', None)
            if (self.parent.paired is not True or self.parent.udid != self.serial or
                    getattr(usb_device, 'connection_type', None) != 'USB'):
                raise TransportError('existing_pairing_required', 'Temperature requires the exact trusted USB device')
            return self.parent
        except _StopRequested:
            return None

    async def _open_rsd(self, remaining_s):
        from pymobiledevice3.services.diagnostics import DiagnosticsService
        from .frame_trace_source import bounded
        from .remote_pairing import RemotePairingPreparationSDK, open_remote_pairing_rsd

        if self._rsd_sdk is None:
            self._rsd_sdk = RemotePairingPreparationSDK(identity_only=False)

        async def call(coro, stage):
            return await bounded(self._rsd_sdk.budget.guard(coro), min(RSD_CONNECT_TIMEOUT_S, remaining_s),
                                 stage=stage, unsettled=self.unsettled, stop_event=self.stop)

        provider, _, services, _ = await open_remote_pairing_rsd(
            self, serial=self.serial, endpoint=self.endpoint, call=call,
            resources=self.resources, set_stage=lambda _: None)
        if DiagnosticsService.RSD_SERVICE_NAME != RSD_DIAGNOSTICS_SERVICE:
            raise TransportError('unsupported_version', 'SDK RSD Diagnostics service contract changed')
        if not isinstance(services.get(RSD_DIAGNOSTICS_SERVICE), dict):
            raise TransportError('service_unavailable', 'Verified RSD did not advertise the Diagnostics relay')
        return provider

    async def rebuild(self, remaining_s):
        started = time.monotonic()
        await self.close()
        remaining_s -= time.monotonic() - started
        if remaining_s <= 0 and not self.stop.is_set():
            raise TransportError('timeout', 'Temperature provider rebuild exceeded total duration')
        return await self.open(remaining_s)

    async def close(self):
        from .timeouts import bounded_cleanup

        parent, self.parent = self.parent, None
        resources, self.resources = self.resources, []
        field = 'rsd_cleanup' if self.endpoint is not None else 'lockdown_cleanup'
        if self.unsettled:
            self.close_status = (field, 'unsettled_open')
            raise TransportError('cleanup_failed', 'Temperature provider open is still unsettled')
        if not resources and parent is None:
            return
        try:
            for _, close in reversed(resources):
                await bounded_cleanup(close, RSD_CLOSE_TIMEOUT_S)
            if parent is not None:
                await bounded_cleanup(parent.close, CLOSE_TIMEOUT_S)
        except Exception as exc:
            self.close_status = (field, type(exc).__name__)
            raise TransportError('cleanup_failed', 'Temperature provider close failed') from exc
        self.close_status = (field, 'local_call_returned')


async def capture(output, serial, stop, *, connect=None, factory=None, interval_s=None,
                  transport_kind='usb', endpoint=None):
    """Keep one exact paired provider in the child for all battery reads."""
    output = Path(output)
    interval_s = INTERVAL_S if interval_s is None else validate_interval(interval_s)
    max_points = FAST_MAX_POINTS if interval_s == 2 else MAX_POINTS
    points_limit = POINTS_LIMIT if interval_s == 2 else FILE_LIMIT
    output.mkdir(exist_ok=False)
    prefix = Cursor()
    report = {'format': 'perfcollectios-temperature-sidecar-v1', 'status': 'complete',
              'interval_s': interval_s, 'scope': 'device', 'file_limit_bytes': FILE_LIMIT,
              'points_file_limit_bytes': points_limit, 'point_limit': max_points,
              'availability_counts': {}, 'remote_cleanup': 'unknown',
              **_route_descriptor(transport_kind)}
    counts = report['availability_counts']
    provider = source = None
    try:
        selected = _endpoint(serial, transport_kind, endpoint)
        selected = {'host': selected[0], 'port': selected[1]} if selected is not None else None
        provider = _TemperatureProvider(serial, selected, stop, connect)
        parent = await provider.open()
        if parent is not None and not stop.is_set():
            with (output / NATIVE_FILE).open('xb') as raw, (output / POINTS_FILE).open('xb') as points, \
                    (output / COMMITS_FILE).open('xb') as commits:
                def emit(value):
                    nonlocal prefix
                    # Record a host clock anchor with each point for alignment with
                    # the public collector's host perf counter and wall clock.
                    anchor_mono = time.monotonic_ns()
                    anchor_perf = time.perf_counter_ns()
                    anchor_utc = time.time_ns()
                    delta = anchor_mono - value['host_observed_monotonic_ns']
                    point = {**value, 'host_observed_perf_ns': anchor_perf - delta,
                             'host_observed_unix_ns': anchor_utc - delta}
                    stamp = _point_stamp(point, prefix)
                    ack = _persist(points, point, points_limit)
                    _persist(commits, {'point_seq': value['point_seq'], 'point_ref': ack['reference']}, COMMITS_LIMIT)
                    prefix = Cursor(commits.tell(), points.tell(), raw.tell(), value['point_seq'] + 1, stamp)
                    availability = value['availability']
                    counts[availability] = counts.get(availability, 0) + 1
                    return ack

                source = TemperatureSource(parent, lambda value: _persist(raw, value), factory=factory,
                    provenance='synthetic' if factory is not None else 'device_capture',
                    interval_s=interval_s, max_points=max_points, max_duration_s=13 * 3600,
                    max_evidence_bytes=FILE_LIMIT, stage_timeout_s=STAGE_TIMEOUT_S, stop_timeout_s=CLOSE_TIMEOUT_S,
                    use_iopm_temperature_contract=True, reconnect_provider=provider.rebuild)
                async with source:
                    await source.run(emit, stop)
    except Exception as exc:
        code = getattr(exc, 'code', None)
        if code is None and transport_kind == 'remote_pairing':
            from .pmd_api import classify_error
            code = classify_error(exc)
        report.update(status='failed', error_type=type(exc).__name__, code=code)
    finally:
        if source is not None and source.last_summary is not None:
            summary = source.last_summary
            report['sampling'] = {key: summary[key] for key in
                                  ('status', 'termination_trigger', 'responses', 'points', 'displayable_points')}
            report['diagnostics_cleanup'] = [{k: item[k] for k in ('action', 'status')}
                                              for item in summary['cleanup']]
            if 'recovery' in summary:
                report['sampling']['recovery'] = summary['recovery']
        if provider is not None:
            try:
                await provider.close()
            except TransportError:
                if report['status'] != 'failed':
                    report.update(status='failed', code='cleanup_failed')
            if provider.close_status is not None:
                field, status = provider.close_status
                report[field] = status
        if report['status'] == 'complete' and stop.is_set():
            report['status'] = 'stopped'
        _publish_report(output, report, prefix)
    return 1 if report['status'] == 'failed' else 0


def descriptor(status, *, interval_s=None, transport_kind='usb'):
    return {'status': status, 'scope': 'device', 'interval_s': INTERVAL_S if interval_s is None else interval_s,
            'relative_to': 'continuous_parent', 'directory': DIRECTORY,
            'points_file': POINTS_FILE, 'evidence_file': NATIVE_FILE, 'commits_file': COMMITS_FILE,
            'report_file': REPORT_FILE, **_route_descriptor(transport_kind)}


async def supervise(output, serial, stop, *, spawn=None, interval_s=None,
                    transport_kind='usb', endpoint=None):
    """Signal normal stop with stdin EOF and forcibly reap only after a bounded grace."""
    interval_s = INTERVAL_S if interval_s is None else validate_interval(interval_s)
    def describe(status):
        return descriptor(status, interval_s=interval_s, transport_kind=transport_kind)

    if stop.is_set():
        return describe('stopped_before_start')
    try:
        selected_endpoint = _endpoint(serial, transport_kind, endpoint)
    except TransportError as exc:
        return {**describe('start_failed'), 'error_type': type(exc).__name__, 'code': exc.code}
    route_args = []
    if selected_endpoint is not None:
        host, port = selected_endpoint
        route_args = ['--transport', 'remote_pairing', '--host', host, '--port', str(port)]
    output = Path(output)
    try:
        output.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return {**describe('start_failed'), 'error_type': type(exc).__name__}
    else:
        return {**describe('start_failed'), 'error_type': 'FileExistsError'}
    env = dict(os.environ)
    paths = [str(Path(__file__).resolve().parents[1])]
    executable = sys.executable
    child_command = ['-m', __name__]
    if os.name == 'nt':
        # A Windows venv python.exe can be a redirector that owns a second
        # process. Reaping that redirector does not prove the writer exited.
        executable = getattr(sys, '_base_executable', sys.executable) or sys.executable
        sdk_sites = tuple(dict.fromkeys(sysconfig.get_path(key) for key in ('purelib', 'platlib')))
        paths.extend(sdk_sites)
        env.pop('__PYVENV_LAUNCHER__', None)
        env[_SDK_SITE_ENV] = os.pathsep.join(sdk_sites)
        # Process the venv's installed .pth files too. pywin32 uses one to
        # expose win32security and load its runtime DLL directories.
        child_command = ['-c', _WINDOWS_SITE_BOOTSTRAP +
                         "import runpy, sys\nrunpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)\n",
                         __name__]
    if env.get('PYTHONPATH'):
        paths.append(env['PYTHONPATH'])
    env['PYTHONPATH'] = os.pathsep.join(dict.fromkeys(path for path in paths if path))
    spawn = spawn or asyncio.create_subprocess_exec
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT_S):
            process = await spawn(executable, '-B', *child_command, '--device', serial,
                '--output', str(output), '--interval-s', str(interval_s), *route_args,
                env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception as exc:
        return {**describe('start_failed'), 'error_type': type(exc).__name__}
    finished = asyncio.create_task(process.wait())
    stopping = asyncio.create_task(stop.wait())
    status = 'finished'
    seal = None
    try:
        done, _ = await asyncio.wait((finished, stopping), return_when=asyncio.FIRST_COMPLETED)
        if finished not in done:
            process.stdin.close()
            try:
                await asyncio.wait_for(asyncio.shield(finished), STOP_GRACE_S)
            except TimeoutError:
                status = 'reaped_after_stop_timeout'
    except asyncio.CancelledError:
        status = 'stop_budget_exhausted'
        raise
    finally:
        process.stdin.close()
        stopping.cancel()
        with suppress(asyncio.CancelledError):
            await stopping
        if not finished.done():
            with suppress(ProcessLookupError):
                process.kill()
            try:
                await asyncio.wait_for(asyncio.shield(finished), REAP_GRACE_S)
            except TimeoutError:
                finished.cancel()
                status = 'reap_unconfirmed'
        if process.returncode is not None:
            if status == 'finished' and process.returncode != 0:
                status = 'child_failed'
            code = 'child_exited_without_seal' if status == 'finished' else status
            try:
                seal = _recover_exited_child(output, process.returncode, code,
                                             interval_s=interval_s, transport_kind=transport_kind)
            except Exception as exc:
                seal = 'recovery_failed'
                if status == 'finished':
                    status = 'child_failed'
                recovery_error = type(exc).__name__
            else:
                recovery_error = None
                if status == 'finished' and seal == 'failed_seal_recovered':
                    status = 'child_failed'
        else:
            recovery_error = None
    exit_code = process.returncode
    result = {**describe(status), 'exit_code': exit_code, 'terminal_seal': seal}
    if recovery_error is not None:
        result['recovery_error_type'] = recovery_error
    return result


async def _child(output, serial, interval_s, transport_kind, endpoint):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def watch_parent():
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            with suppress(RuntimeError):  # Normal completion may already have closed the loop.
                loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=watch_parent, daemon=True, name='temperature-parent-watch').start()
    return await capture(output, serial, stop, interval_s=interval_s,
                         transport_kind=transport_kind, endpoint=endpoint)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', required=True, help='Explicit paired device UDID')
    parser.add_argument('--transport', choices=('usb', 'remote_pairing'), default='usb')
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--output', required=True, type=Path, help='Fresh sidecar directory')
    parser.add_argument('--interval-s', type=int, choices=(2, 10), default=INTERVAL_S)
    args = parser.parse_args(argv)
    endpoint = None if args.host is None and args.port is None else {'host': args.host, 'port': args.port}
    return asyncio.run(_child(args.output, args.device, args.interval_s, args.transport, endpoint))


if __name__ == '__main__':
    raise SystemExit(main())
