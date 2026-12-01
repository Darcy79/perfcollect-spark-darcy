"""Physical container for sealed continuous source segments.

The caller serializes packing with producers and readers of the directory.
ZIP members are relative to segments/. An unpack target is a fresh segments path.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import zipfile
import zlib

from .continuous_codec import RECORD_BYTES
from .continuous_verify import FILES, LEAN_FILES


_SEALS = {'raw-seal.json', 'derived-seal.json'}
_RAW = {'ios-continuous-raw-seal-v1': FILES, 'ios-continuous-observation-seal-v2': LEAN_FILES}
_SEGMENT = re.compile(r'[0-9]{6}')
_SHA = re.compile(r'[0-9a-f]{64}')
_CHUNK = 1024**2


def _limits(max_files, max_bytes):
    if any(type(value) is not int or value <= 0 for value in (max_files, max_bytes)):
        raise ValueError('Segment bundle limits must be positive integers')


def _stat(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('Unexpected file type or reparse point in segment bundle')
    return info


def _directory(path):
    path = Path(os.path.abspath(path))
    for directory in (*reversed(path.parents), path):
        _stat(directory, stat.S_ISDIR)
    return path


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _member(name):
    parts = name.split('/')
    if (len(parts) != 3 or parts[0] not in FILES or not _SEGMENT.fullmatch(parts[1])
            or parts[2] not in FILES[parts[0]] | LEAN_FILES[parts[0]] | _SEALS):
        raise ValueError('Unexpected segment bundle member')
    return tuple(parts)


def _inventory(root, max_files, max_bytes):
    entries = {}
    size = 0
    for source in root.iterdir():
        if source.name not in FILES:
            raise ValueError('Unexpected segment bundle source')
        _stat(source, stat.S_ISDIR)
        count = len(entries)
        for segment in source.iterdir():
            _stat(segment, stat.S_ISDIR)
            if not _SEGMENT.fullmatch(segment.name):
                raise ValueError('Unexpected segment ID')
            prior = len(entries)
            for child in segment.iterdir():
                name = f'{source.name}/{segment.name}/{child.name}'
                _member(name)
                info = _stat(child, stat.S_ISREG)
                size += info.st_size
                if name in entries or len(entries) >= max_files or size > max_bytes:
                    raise ValueError('Duplicate segment member or bundle limits exceeded')
                entries[name] = _stamp(info)
            if len(entries) == prior:
                raise ValueError('Empty segment directory')
        if len(entries) == count:
            raise ValueError('Empty source directory')
    if not entries:
        raise ValueError('Empty segment bundle')
    return entries


def _copy(source, expected, destination=None):
    digest = hashlib.sha256()
    remaining = expected
    while remaining:
        data = source.read(min(_CHUNK, remaining))
        if not data:
            raise ValueError('Truncated segment member')
        remaining -= len(data)
        digest.update(data)
        if destination is not None:
            destination.write(data)
    if source.read(1):
        raise ValueError('Segment member exceeds its declared size')
    return expected, digest.hexdigest()


def _sealed(entries, read_seal):
    groups = {}
    for name in entries:
        source, segment, leaf = _member(name)
        groups.setdefault((source, segment), set()).add(leaf)
    previous = {}
    for (source, segment), leaves in sorted(groups.items()):
        if not _SEALS <= leaves:
            raise ValueError('Segment is missing a seal')
        prefix = f'{source}/{segment}/'

        def seal(leaf):
            name = prefix + leaf
            size = entries[name][0]
            if not 0 < size <= RECORD_BYTES:
                raise ValueError('Segment seal size outside bounds')
            value = json.loads(read_seal(name, size))
            if (type(value) is not dict or value.get('source') != source
                    or type(value.get('segment_id')) is not int or value['segment_id'] != int(segment)
                    or type(value.get('files')) is not list or len(value['files']) > len(leaves)):
                raise ValueError('Invalid segment seal identity or files')
            return value

        raw = seal('raw-seal.json')
        derived = seal('derived-seal.json')
        allowed = _RAW.get(raw.get('format'))
        prior_segment, prior_seq, prior_sha = previous.get(source, (-1, 0, None))
        if (allowed is None or derived.get('format') != 'ios-continuous-derived-seal-v1'
                or derived.get('raw_seal_sha256') != entries[prefix + 'raw-seal.json'][1]
                or type(raw.get('first_source_seq')) is not int
                or type(raw.get('last_source_seq')) is not int
                or int(segment) != prior_segment + 1
                or raw.get('previous_raw_seal_sha256') != prior_sha
                or not raw['first_source_seq'] == prior_seq + 1 <= raw['last_source_seq']
                or type(derived.get('last_derived_source_seq')) is not int
                or derived['last_derived_source_seq'] != raw['last_source_seq']):
            raise ValueError('Invalid raw and derived seal binding')
        covered = set()
        for record in (raw, derived):
            declared = set()
            for ref in record['files']:
                if type(ref) is not dict:
                    raise ValueError('Invalid sealed file reference')
                leaf, length, digest = ref.get('file'), ref.get('length'), ref.get('sha256')
                if (type(leaf) is not str or leaf not in allowed[source] or leaf in declared
                        or type(length) is not int or length < 0 or type(digest) is not str
                        or not _SHA.fullmatch(digest) or ref.get('failed') is not False
                        or entries.get(prefix + leaf) != (length, digest)):
                    raise ValueError('Unlisted, duplicate or changed sealed file')
                declared.add(leaf)
            if record is raw and ('observations.jsonl' if allowed is LEAN_FILES else 'payloads.jsonl') not in declared:
                raise ValueError('Segment is missing its raw index')
            covered.update(declared)
        if covered != leaves - _SEALS:
            raise ValueError('Segment contains files outside its seals')
        previous[source] = (int(segment), raw['last_source_seq'], entries[prefix + 'raw-seal.json'][1])


def _zip_bounds(stream, size, max_files, max_bytes):
    # Only the single-disk, comment-free layout produced by this module.
    # Bound the directory before ZipFile reads it into memory.
    if not 22 <= size <= max_bytes + max_bytes // 100 + 512 * max_files + 1024:
        raise ValueError('Segment ZIP physical size outside bounds')
    stream.seek(size - 22)
    signature, disk, central_disk, count_disk, count, central_size, offset, comment = struct.unpack(
        '<4s4H2IH', stream.read(22))
    if (signature, disk, central_disk, count_disk, comment) != (b'PK\x05\x06', 0, 0, count, 0):
        raise ValueError('Invalid segment ZIP end record')
    end = size - 22
    if end >= 76:
        stream.seek(end - 20)
        locator, locator_disk, position, disks = struct.unpack('<4sIQI', stream.read(20))
        if locator == b'PK\x06\x07':
            if locator_disk or disks != 1 or position != end - 76:
                raise ValueError('Invalid ZIP64 segment directory locator')
            stream.seek(position)
            sig, length, _, _, disk, central_disk, count_disk, count, central_size, offset = struct.unpack(
                '<4sQ2H2I4Q', stream.read(56))
            if (sig, length, disk, central_disk, count_disk) != (b'PK\x06\x06', 44, 0, 0, count):
                raise ValueError('Invalid ZIP64 segment directory')
            end = position
    if not 0 < count <= max_files or not count * 46 <= central_size <= count * 192 or offset + central_size != end:
        raise ValueError('ZIP central directory outside segment bounds')
    return count


def _archive_entries(bundle, max_files, max_bytes, target=None):
    info = _stat(bundle, stat.S_ISREG)
    with bundle.open('rb') as stream:
        if _stamp(os.fstat(stream.fileno())) != _stamp(info):
            raise ValueError('Segment ZIP changed on open')
        count = _zip_bounds(stream, info.st_size, max_files, max_bytes)
        with zipfile.ZipFile(stream) as archive:
            members = archive.infolist()
            if len(members) != count:
                raise ValueError('ZIP member count differs from directory')
            entries = {}
            size = 0
            for member in members:
                name = member.filename
                _member(name)
                kind = stat.S_IFMT(member.external_attr >> 16)
                size += member.file_size
                if (name in entries or name != member.orig_filename or member.is_dir()
                        or kind not in (0, stat.S_IFREG)
                        or member.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)
                        or member.flag_bits & 1 or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or size > max_bytes or member.header_offset < 0):
                    raise ValueError('Invalid, duplicate or oversized ZIP member')
                entries[name] = None
            for member in members:
                name = member.filename
                with archive.open(member) as reader:
                    if target is None:
                        entries[name] = _copy(reader, member.file_size)
                    else:
                        path = target / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with path.open('xb') as writer:
                            entries[name] = _copy(reader, member.file_size, writer)
            _sealed(entries, lambda name, size: archive.read(name))
        if _stamp(os.fstat(stream.fileno())) != _stamp(info):
            raise ValueError('Segment ZIP changed during verification')
    return entries


def _source_entries(root, inventory, archive=None):
    entries = {}
    for name, stamp in sorted(inventory.items()):
        path = root / name
        if _stamp(_stat(path, stat.S_ISREG)) != stamp:
            raise ValueError('Segment member changed')
        with path.open('rb') as reader:
            if _stamp(os.fstat(reader.fileno())) != stamp:
                raise ValueError('Segment member changed on open')
            if archive is None:
                entries[name] = _copy(reader, stamp[2])
            else:
                with archive.open(name, 'w', force_zip64=True) as writer:
                    entries[name] = _copy(reader, stamp[2], writer)
            if _stamp(os.fstat(reader.fileno())) != stamp:
                raise ValueError('Segment member changed during copy')
    return entries


def _remove(path, parent):
    if path.parent != parent:
        raise ValueError('Unsafe segment staging cleanup path')
    _stat(path, stat.S_ISDIR)
    shutil.rmtree(path)


def _sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def pack_segments(native: Path, *, max_files: int, max_bytes: int) -> bool:
    """Publish a verified segments.zip before retiring the original tree.

    True means the published ZIP is ready and segments/ is absent. Refusal,
    IO failure or a busy directory returns False. Existing ZIPs are never replaced.
    """
    _limits(max_files, max_bytes)
    temporary = retired = None
    try:
        native = _directory(native)
        segments = native / 'segments'
        bundle = native / 'segments.zip'
        try:
            root_stamp = _stamp(_stat(segments, stat.S_ISDIR))
        except FileNotFoundError:
            _archive_entries(bundle, max_files, max_bytes)
            return True
        inventory = _inventory(segments, max_files, max_bytes)
        try:
            _stat(bundle, stat.S_ISREG)
        except FileNotFoundError:
            fd, name = tempfile.mkstemp(prefix='.segments-', suffix='.zip.tmp', dir=native)
            temporary = Path(name)
            with os.fdopen(fd, 'w+b') as stream:
                with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                    entries = _source_entries(segments, inventory, archive)
                stream.flush()
                os.fsync(stream.fileno())
            if _archive_entries(temporary, max_files, max_bytes) != entries:
                raise ValueError('Written segment ZIP differs from original')
            if (_stamp(_stat(segments, stat.S_ISDIR)) != root_stamp
                    or _inventory(segments, max_files, max_bytes) != inventory):
                raise ValueError('Segment tree changed before publication')
            # Same-directory hard-link publication is atomic and fails if a
            # different writer has already published the destination.
            os.link(temporary, bundle)
        else:
            entries = _source_entries(segments, inventory)
            if _archive_entries(bundle, max_files, max_bytes) != entries:
                raise ValueError('Existing segment ZIP differs from original')
        _sync_directory(native)
        if (_stamp(_stat(segments, stat.S_ISDIR)) != root_stamp
                or _inventory(segments, max_files, max_bytes) != inventory):
            raise ValueError('Segment tree changed before retirement')
        retired = Path(tempfile.mkdtemp(prefix='.segments-retired-', dir=native))
        segments.rename(retired / 'segments')
        # A failed or interrupted cleanup leaves the verified ZIP available.
        return True
    except (OSError, ValueError, TypeError, zipfile.BadZipFile, zlib.error, struct.error, EOFError, RuntimeError):
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        if retired is not None:
            try:
                _remove(retired, native)
            except (OSError, ValueError):
                pass


def unpack_segments(bundle: Path, target: Path, *, max_files: int, max_bytes: int) -> None:
    """Verify and unpack into a new segments directory under a private native directory."""
    _limits(max_files, max_bytes)
    bundle, target = Path(bundle), Path(target)
    bundle = _directory(bundle.parent) / bundle.name
    parent = _directory(target.parent)
    target = parent / target.name
    if target.name != 'segments':
        raise ValueError('Segment bundle target must be named segments')
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(target)
    staging = Path(tempfile.mkdtemp(prefix='.segments-unpack-', dir=parent))
    try:
        try:
            _archive_entries(bundle, max_files, max_bytes, staging)
        except (TypeError, zipfile.BadZipFile, zlib.error, struct.error, EOFError, RuntimeError) as exc:
            raise ValueError('Invalid segment ZIP') from exc
        staging.rename(target)
    finally:
        if staging.exists():
            try:
                _remove(staging, parent)
            except (OSError, ValueError):
                pass

