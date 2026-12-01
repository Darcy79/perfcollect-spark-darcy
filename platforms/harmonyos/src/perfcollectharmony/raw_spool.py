"""Exclusive bounded raw-byte journal; no device commands or full-stream buffer."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import gzip
import hashlib
import json
import os
import stat
import zlib


DEFAULT_SPOOL_SEGMENTS = 8192
DEFAULT_SPOOL_INDEX_BYTES = 4 * 1024 * 1024
MAX_SPOOL_RAW_BYTES = 128 * 1024 * 1024
MAX_SPOOL_SEGMENTS = 32768
MAX_SPOOL_INDEX_BYTES = 8 * 1024 * 1024
_SPOOL_FILE_LIMITS = {'raw.bin': MAX_SPOOL_RAW_BYTES, 'segments.jsonl': MAX_SPOOL_INDEX_BYTES,
                      'manifest.json': 256 * 1024}
_COMPRESSIBLE_FILES = frozenset(('raw.bin', 'segments.jsonl'))


def validate_spool_limits(max_bytes, max_segments, max_index_bytes):
    if type(max_bytes) is not int or not 65536 <= max_bytes <= MAX_SPOOL_RAW_BYTES:
        raise ValueError('raw quota must be 64KiB..128MiB')
    if type(max_segments) is not int or not 1 <= max_segments <= MAX_SPOOL_SEGMENTS:
        raise ValueError('segment count must be 1..32768')
    if type(max_index_bytes) is not int or not 256 <= max_index_bytes <= MAX_SPOOL_INDEX_BYTES:
        raise ValueError('index quota must be 256B..8MiB')


class SpoolQuotaExceeded(RuntimeError):
    def __init__(self, limit):
        self.limit = limit
        super().__init__(f'{limit} quota exceeded before writing this chunk')


@dataclass(frozen=True)
class SpooledCommandResult:
    argv: tuple
    returncode: int
    stdout_prefix: str = ''
    stderr_prefix: str = ''
    raw_complete: bool = False
    local_process_reaped: bool | None = None
    local_process_id: int | None = None
    process_exit_observed_host_monotonic_ns: int | None = None
    observed_output_bytes: int = 0
    persisted_output_bytes: int = 0
    unpersisted_observed_bytes: int = 0
    spool_directory: str = ''
    segment_count: int = 0
    persisted_stdout_sha256: str = ''
    persisted_stderr_sha256: str = ''
    timed_out: bool = False
    quota_exceeded: bool = False
    stop_requested: bool = False
    reason: str | None = None
    remote_cleanup: str = 'unverified'
    stop_error: str | None = None
    exceeded_quota: str | None = None

    @property
    def transport_ok(self):
        return (self.returncode == 0 and self.raw_complete and not self.timed_out
                and not self.quota_exceeded and self.stop_error is None)


class RawSpool:
    def __init__(self, path, *, max_bytes=8*1024*1024,
                 max_segments=DEFAULT_SPOOL_SEGMENTS, max_index_bytes=DEFAULT_SPOOL_INDEX_BYTES):
        validate_spool_limits(max_bytes, max_segments, max_index_bytes)
        self.path=Path(path).resolve();self.path.mkdir(parents=True,exist_ok=False)
        self.max_bytes=max_bytes;self.max_segments=max_segments;self.max_index_bytes=max_index_bytes
        self.bytes_written=0;self.index_bytes=0;self.segment_count=0;self.closed=False
        self.hashes={s:hashlib.sha256() for s in ('stdout','stderr')}
        self.owner_pid=None;self.local_process_reaped=None;self.exit_ns=None
        self.raw=(self.path/'raw.bin').open('xb',buffering=0)
        try:self.index=(self.path/'segments.jsonl').open('xb',buffering=0)
        except BaseException:self.raw.close();raise

    def append(self,stream,data,stamp):
        if self.closed:raise ValueError('closed raw spool')
        if stream not in self.hashes or not isinstance(data,bytes) or type(stamp) is not int:
            raise ValueError('stdout/stderr bytes and integer receive stamp required')
        record={'segment_id':self.segment_count,'stream':stream,'offset':self.bytes_written,
            'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),'received_host_monotonic_ns':stamp}
        line=(json.dumps(record,separators=(',',':'))+'\n').encode('utf-8')
        for limit, exceeds in (
                ('max_raw_bytes', self.bytes_written + len(data) > self.max_bytes),
                ('max_segments', self.segment_count >= self.max_segments),
                ('max_index_bytes', self.index_bytes + len(line) > self.max_index_bytes)):
            if exceeds:
                raise SpoolQuotaExceeded(limit)
        if self.raw.write(data)!=len(data):raise OSError('short raw spool write')
        os.fsync(self.raw.fileno())
        if self.index.write(line)!=len(line):raise OSError('short spool index write')
        os.fsync(self.index.fileno())
        self.bytes_written+=len(data);self.index_bytes+=len(line);self.segment_count+=1
        self.hashes[stream].update(data)
        return record

    def result(self,argv,returncode,**kwargs):
        observed=kwargs.pop('observed_output_bytes',0)
        return SpooledCommandResult(tuple(argv),returncode,spool_directory=str(self.path),
            persisted_output_bytes=self.bytes_written,segment_count=self.segment_count,
            local_process_id=self.owner_pid,local_process_reaped=self.local_process_reaped,
            process_exit_observed_host_monotonic_ns=self.exit_ns,
            observed_output_bytes=observed,unpersisted_observed_bytes=max(0,observed-self.bytes_written),
            persisted_stdout_sha256=self.hashes['stdout'].hexdigest(),
            persisted_stderr_sha256=self.hashes['stderr'].hexdigest(),**kwargs)

    def finish(self,outcome):
        if self.closed:return
        try:
            physical=os.fstat(self.raw.fileno()).st_size
            manifest={'format':'harmony-raw-spool-v1','indexed_raw_bytes':self.bytes_written,
                'physical_raw_bytes':physical,'index_bytes':self.index_bytes,'segments':self.segment_count,
                'quota_bytes':self.max_bytes,'quota_segments':self.max_segments,
                'quota_index_bytes':self.max_index_bytes,'outcome':outcome,'local_process_id':self.owner_pid,
                'local_process_reaped':self.local_process_reaped,'remote_cleanup':'unverified',
                'hash_scope':'only indexed durable chunks; omitted/unobserved bytes are unknown'}
            with (self.path/'manifest.json').open('x',encoding='utf-8') as target:
                json.dump(manifest,target,ensure_ascii=False,indent=2);target.flush();os.fsync(target.fileno())
        finally:
            self.closed=True
            try:self.raw.close()
            finally:self.index.close()


@contextmanager
def open_owned_spool_file(directory, name):
    """Open logical spool bytes, preferring the live/plain file over its gzip sidecar."""
    if name not in _SPOOL_FILE_LIMITS:
        raise ValueError('unknown owned spool logical file')
    root = Path(directory)
    if root.is_symlink():
        raise ValueError('owned spool directory must not be a symlink')
    path = root / name
    compressed = False
    try:
        info = path.lstat()
    except FileNotFoundError:
        if name not in _COMPRESSIBLE_FILES:
            raise
        path = path.with_name(name + '.gz')
        info = path.lstat()
        compressed = True
    limit = _SPOOL_FILE_LIMITS[name]
    # Incompressible gzip input can be slightly larger than the logical file.
    physical_limit = limit + max(65536, limit // 100) if compressed else limit
    if not stat.S_ISREG(info.st_mode) or info.st_size > physical_limit:
        raise ValueError('invalid owned spool archive file')
    if not compressed:
        with path.open('rb') as source:
            yield source
        return
    try:
        with gzip.open(path, 'rb') as source:
            yield source
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError('invalid owned spool gzip file: ' + name) from exc


def owned_spool_archive(directory,session_id):
    """Read finalized files only; portable relative names, no copying or writes."""
    if Path(directory).is_symlink():raise ValueError('owned spool directory must not be a symlink')
    root=Path(directory).resolve()
    files=[]
    for name, limit in _SPOOL_FILE_LIMITS.items():
        digest = hashlib.sha256()
        size = 0
        with open_owned_spool_file(root, name) as source:
            for block in iter(lambda: source.read(min(262144, limit - size + 1)), b''):
                size += len(block)
                if size > limit:
                    raise ValueError('owned spool archive logical file exceeds size limit: ' + name)
                digest.update(block)
        files.append({'file':root.name+'/'+name,'bytes':size,'sha256':digest.hexdigest()})
    manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('format')!='harmony-raw-spool-v1':raise ValueError('invalid raw manifest format')
    if manifest['physical_raw_bytes']!=files[0]['bytes']:raise ValueError('raw physical length differs from manifest')
    return {'format':'harmony-owned-spool-archive-v1','session_id':session_id,'directory':root.name,
        'source_directory':str(root),'files':files,
        'raw_complete':bool(manifest['outcome'].get('raw_complete')),
        'indexed_raw_bytes':manifest['indexed_raw_bytes'],'physical_raw_bytes':manifest['physical_raw_bytes'],
        'control_location':'nonce frames in indexed raw stdout/stderr; not metric data',
        'remote_exit_proof':'separate owned_probe terminal; raw EOF alone is insufficient'}


def verify_owned_spool_archive(directory,archive,session_id):
    """Rehash the copied bundle for history/export, without HDC or native loads."""
    actual=owned_spool_archive(directory,session_id)
    if archive.get('format')!=actual['format'] or archive.get('session_id')!=session_id:
        raise ValueError('owned spool archive session/format mismatch')
    for key in ('files','directory','raw_complete','indexed_raw_bytes','physical_raw_bytes'):
        if archive.get(key)!=actual[key]:raise ValueError('owned spool archive integrity mismatch: '+key)
    return actual
