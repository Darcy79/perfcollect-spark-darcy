"""Recover legacy chart points from the exact Sysmon observation named by each batch."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import stat
import struct
import zipfile
import zlib

from .ios_continuous_evidence import _segment_codec
from .ios_continuous_points import _reference

_KEY = 'process.thread_count'
_CORE = 'cpu.process_percent_of_core'
_MEMORY = 'memory.phys_footprint_bytes'
_FILE = 'process-observations.jsonl'
_MAX_SEGMENTS = 3072
_MAX_RECORD = 64 * 1024
_MAX_SEGMENT = 16 * 1024**2
_UNAVAILABLE = (OSError, EOFError, ValueError, KeyError, IndexError, TypeError, AttributeError,
                RecursionError, RuntimeError, zipfile.BadZipFile, zlib.error, struct.error)


def _checked(root, relative):
    path = root
    for part in relative.split('/'):
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Linked Sysmon evidence')
    return path


def _root(report):
    return _checked(Path(report).parent, 'ios-continuous/source/continuous')


def _stream_name(run):
    if not isinstance(run, str) or not re.fullmatch('[a-fA-F0-9-]{36}', run):
        raise ValueError('Invalid stream session')
    return f'stream-{run}.native.jsonl'


def history_key(report, digest, stream_run=None):
    """A copied report may gain or lose its original evidence independently of JSONL."""
    key = hashlib.sha256(b'ios-sysmon-thread-v2\0' + digest)
    def stamp(path):
        s = path.stat()
        key.update(str((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)).encode())
    try:
        if stream_run:
            stamp(_checked(Path(report).parent, _stream_name(stream_run)))
            return key.digest()
        root = _root(report)
        if (root / 'segments.zip').is_file():
            stamp(_checked(root, 'segments.zip'))
        else:
            folder = _checked(root, 'segments/sysmon')
            for i, child in enumerate(folder.iterdir()):
                if i >= _MAX_SEGMENTS:
                    raise ValueError('Too many segments')
                if re.fullmatch('[0-9]{6}', child.name):
                    key.update(child.name.encode())
                    try:
                        stamp(_checked(folder, child.name + '/' + _FILE))
                    except FileNotFoundError:
                        continue
    except (OSError, ValueError):
        key.update(b'unavailable')
    return key.digest()


class _Observations:
    def __init__(self, report, stack):
        self.root = _root(report)
        self.archive = None
        self.segment = -1
        self.data = b''
        if (self.root / 'segments.zip').is_file():
            bundle = _checked(self.root, 'segments.zip')
            stream = stack.enter_context(bundle.open('rb'))
            _segment_codec()._zip_bounds(stream, bundle.stat().st_size, _MAX_SEGMENTS * 16 + 16, 18 * 1024**3)
            self.archive = stack.enter_context(zipfile.ZipFile(stream))

    def read(self, ref):
        segment = ref['segment_id']
        if segment < self.segment or segment >= _MAX_SEGMENTS or ref['length'] > _MAX_RECORD:
            return None
        if segment != self.segment:
            self.segment, self.data = segment, b''
            name = f'sysmon/{segment:06d}/{_FILE}'
            if self.archive:
                member = self.archive.getinfo(name)
                if member.file_size > _MAX_SEGMENT or member.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
                    return None
                self.data = self.archive.read(member)
            else:
                with _checked(self.root, 'segments/' + name).open('rb') as stream:
                    self.data = stream.read(_MAX_SEGMENT)
        start = ref['offset']
        raw = self.data[start:start + ref['length']]
        if len(raw) == ref['length'] and hashlib.sha256(raw).hexdigest() == ref['sha256']:
            return json.loads(raw)


def _metric(sample, record):
    window = sample['native_window']
    if not record or not window or window != record['native_window']:
        return
    target = sample['target']
    instance = target['process_instance']
    decoded = record['decoded_process']
    if decoded['$type'] != 'dict' or instance['source'] != 'sysmon' or instance['field'] not in ('uniqueID', 'startAbsTime'):
        return
    attrs = dict(decoded['items'])
    if len(attrs) != len(decoded['items']):
        return
    for field, expected in (('pid', target['process_id']), (instance['field'], instance['value'])):
        if type(expected) is not int or expected <= 0 or type(attrs[field]) is not int or attrs[field] != expected:
            return
    return _thread_metric(sample, attrs['threadCount'])


def _thread_metric(sample, count, source_key=_CORE):
    if type(count) is int and 0 <= count < 2**32:
        return {'value': count, 'unit': 'count', 'scope': 'process', 'statistic': 'gauge',
                'display_name': 'Process thread count', 'source': 'pymobiledevice3.sysmontap.threadCount',
                'source_version': sample['metrics'][source_key]['source_version'],
                'semantic_status': 'source_defined_unverified', 'quality': 'unverified',
                'reason': 'Native process thread count at observation'}


def _legacy_stream(report, events, run):
    """Before segmented storage the first Sysmon packet declared the process array columns."""
    try:
        name = _stream_name(run)
        path = _checked(Path(report).parent, name)
        if path.stat().st_size > 64 * 1024**2:
            raise ValueError('Oversized stream')
        stream = path.open('rb')
    except _UNAVAILABLE:
        yield from events
        return

    def read(ref, kind):
        size, start = ref['length'], ref['offset']
        if (ref['file'] != name or ref['format'] != 'sdk-decoded-sidecar-v1'
                or type(size) is not int or not 0 < size <= 4 * 1024**2
                or type(start) is not int or not 0 <= start < 64 * 1024**2):
            raise ValueError('Invalid stream reference')
        stream.seek(start)
        raw = stream.read(size)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != ref['sha256']:
            raise ValueError('Invalid stream digest')
        record = json.loads(raw)
        if record['seq'] != ref['record_seq'] or record['kind'] != kind:
            raise ValueError('Invalid stream record')
        return record['value']

    columns = None
    with stream:
        for row in events:
            payload = row.get('payload') or {}
            samples = payload.get('samples') or []
            if row.get('event') != 'sample_batch' or len(samples) != 1:
                yield row
                continue
            sample, = samples
            metrics = sample['metrics']
            if _KEY in metrics or _MEMORY not in metrics:
                yield row
                continue
            try:
                refs = json.loads(payload['raw_evidence']['text'])['native_evidence_ref']
                point = read(refs['projection'], 'point_projection')
                projection = point['projection']
                target = sample['target']
                pid = target['process_id']
                if (point['packet_ref'] != refs['packet'] or projection['session_id'] != run
                        or projection['pid'] != pid or projection['device_id'] != target['device_id']
                        or projection['app_id'] != target['app_id']
                        or str(projection['instance']) != target['process_instance']['value']
                        or projection['point_seq'] != sample['sequence']['adapter_observation_seq']
                        or projection['host_observed_monotonic_ns'] != sample['source_timestamp']['value']):
                    raise ValueError('Mismatched projection')
                packet = read(refs['packet'], 'native_record')
                if packet['kind'] != 'sdk_packet' or packet['complete'] is not True:
                    raise ValueError('Incomplete Sysmon packet')
                items = [dict(entry['items']) for entry in packet['value']]
                for entry in items:
                    if 'ProcessesAttributes' in entry:
                        columns = entry['ProcessesAttributes']
                proc = items[projection['native_item_index']]
                start, end = proc['StartMachAbsTime'], proc['EndMachAbsTime']
                if (not columns or len(set(columns)) != len(columns)
                        or type(start) is not int or type(end) is not int or not 0 <= start < end):
                    raise ValueError('Invalid Sysmon columns or timestamps')
                if 'process_observation' in projection:
                    window = projection['process_observation']['native_window']
                    if (start, end) != (window['start'], window['end']):
                        raise ValueError('Mismatched observation window')
                # The first memory-only streams stored the host timestamp and
                # exact packet reference but no second copy of the Mach window.
                elif (projection.get('protocol') != 'perfcollectios-live-v1' or set(metrics) != {_MEMORY}
                      or metrics[_MEMORY].get('source') != 'pymobiledevice3.sysmontap.physFootprint'
                      or sample['source_timestamp']['clock_domain'] != 'host.monotonic.sysmon_observation'
                      or metrics[_MEMORY]['value'] != projection['phys_footprint_bytes']):
                    raise ValueError('Missing columns or mismatched window')
                values, = [v['items'] for k, v in proc['Processes']['items'] if k == pid]
                attrs = dict(zip(columns, values, strict=True))
                if (attrs['pid'] != pid or ['uniqueID', attrs['uniqueID']] != projection['instance']
                        or attrs['physFootprint'] != projection['phys_footprint_bytes']):
                    raise ValueError('Mismatched process')
                metric = _thread_metric(sample, attrs['threadCount'], _CORE if _CORE in metrics else _MEMORY)
                if metric:
                    row = _with_metric(row, sample, metric)
            except _UNAVAILABLE:
                pass
            yield row


def _with_metric(row, sample, metric):
    updated = {**sample, 'metrics': {**sample['metrics'], _KEY: metric}}
    return {**row, 'payload': {**row['payload'], 'samples': [updated]}}


def chart_events(report, events):
    """Only a historical projection may acquire this field. Never overwrite native gaps."""
    events = iter(events)
    meta = next(events)
    yield meta
    run = meta.get('session_id')
    if meta.get('platform') != 'ios' or not run:
        yield from events
        return
    if not meta.get('continuous_request'):
        yield from _legacy_stream(report, events, run)
        return
    with ExitStack() as stack:
        source = None
        for row in events:
            payload = row.get('payload') or {}
            point = payload.get('continuous_point') or {}
            samples = payload.get('samples') or []
            if (row.get('event') == 'sample_batch' and point.get('source') == 'sysmon'
                    and point.get('run_id') == run and len(samples) == 1
                    and type(point.get('seq')) is int and point['seq'] >= 0
                    and samples[0].get('sample_id') == f"{run}:{point['seq']}"
                    and samples[0].get('observation_source') == 'sysmon' and _KEY not in samples[0]['metrics']):
                sample = samples[0]
                try:
                    ref, = point['evidence_refs']['derived']
                    _reference(ref, run, {'sysmon': {_FILE}})
                except _UNAVAILABLE:
                    yield row
                    continue
                if source is None:
                    try:
                        source = _Observations(report, stack)
                    except _UNAVAILABLE:
                        yield row
                        yield from events
                        return
                try:
                    metric = _metric(sample, source.read(ref))
                    if metric:
                        row = _with_metric(row, sample, metric)
                except _UNAVAILABLE:
                    # A single corrupt reference must not suppress later windows.
                    pass
            yield row
