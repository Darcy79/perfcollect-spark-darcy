"""Build a portable history ZIP after verifying its public report and evidence."""
from collections import OrderedDict, deque
import json
import os
from pathlib import Path
from platform_paths import COLLECTOR_DIR
import sys
import threading
import zipfile

from perfcollect.storage.capture_storage import DETAIL_SUFFIXES, existing_sample_detail, report_detail_path
from platform_capture import FORMAT, MAX_BYTES, read_event_records, read_events, read_report_rows, restore_record
from perfcollect.storage.platform_evidence import requires_archive, verified_archive


REPORT_ARTIFACT_SUFFIXES = (
    ".jsonl", ".html", ".csv", ".annotations.json", ".events.jsonl",
    ".samples.jsonl", ".crash.log", ".jsonl.remark.txt", ".evidence.json",
)

_CACHE_BYTES = 8 * 1024 * 1024
_ENTRY_BYTES = 4 * 1024 * 1024
_PROJECTIONS = OrderedDict()
_CACHE_LOCK = threading.Lock()
_PARALLEL_MIN = 8 * 1024 * 1024
_WORKER_RECORD_BYTES = 512 * 1024
_POOL_SLOT = threading.Lock()


def _artifacts(primary):
    for suffix in REPORT_ARTIFACT_SUFFIXES:
        if suffix in DETAIL_SUFFIXES:
            try:
                item = (existing_sample_detail(primary) if suffix == ".samples.jsonl"
                        else report_detail_path(primary, suffix))
            except ValueError:
                continue
            path = Path(item)
        else:
            path = primary.with_suffix(suffix)
        if not path.is_symlink() and path.is_file() and os.path.realpath(path) == str(path):
            yield path


def _harmony_evidence_row(event):
    if event.get("event") != "sample_batch":
        return event
    # The Harmony verifier compares both copies of each public window's reference.
    raw = event.get("payload", {}).get("raw_evidence")
    return {"event": "sample_batch", "payload": {"raw_evidence": raw}}


def _remember(events, key, digest, *, for_history=False):
    """Keep only bounded serialized evidence inputs, after consuming the exact file."""
    body = bytearray(b"[")
    for event in events:
        if body is not None:
            row = _harmony_evidence_row(event) if for_history else event
            entry = json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            if len(body) + len(entry) + 2 > _ENTRY_BYTES:
                body = None
            else:
                if len(body) > 1:
                    body.extend(b",")
                body.extend(entry)
        yield event
    if digest.digest() != key:
        if for_history:
            return  # The history route handles a changing file independently.
        raise ValueError("报告在打包期间发生变化")
    if body is not None:
        body.extend(b"]")
        with _CACHE_LOCK:
            _PROJECTIONS[key] = bytes(body)
            _PROJECTIONS.move_to_end(key)
            while len(_PROJECTIONS) > 16 or sum(map(len, _PROJECTIONS.values())) > _CACHE_BYTES:
                _PROJECTIONS.popitem(last=False)


def remember_history_evidence(events, key, digest):
    return _remember(events, key, digest, for_history=True)


def _decode_windows(records):
    return [_harmony_evidence_row(restore_record(*record)) for record in records]


def _worker_eligible(value):
    return (value.get("event") == "compressed_event" and type(value.get("size")) is int
            and 0 < value["size"] <= _WORKER_RECORD_BYTES
            and isinstance(value.get("data"), str) and len(value["data"]) <= _WORKER_RECORD_BYTES)


def _batches(records):
    batch = []
    for record in records:
        if not _worker_eligible(record[0]):
            if batch:
                yield True, batch
                batch = []
            yield False, [record]
        else:
            batch.append(record)
            if len(batch) == 8:  # At most 4 MiB expanded per submitted batch.
                yield True, batch
                batch = []
    if batch:
        yield True, batch


def _watch_zip_host():
    # Windows pools normally wait on their queue forever if the history service
    # is killed. The parent's kernel handle also signals on abnormal termination.
    from multiprocessing import parent_process
    parent = parent_process()
    def exit_with_host():
        parent.join()
        os._exit(0)
    threading.Thread(target=exit_with_host, daemon=True).start()


def _parallel_rows(path, digest):
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context
    pending = deque()
    with ProcessPoolExecutor(2, mp_context=get_context("spawn"),
                             initializer=_watch_zip_host) as pool:
        for submit, batch in _batches(read_event_records(path, digest=digest)):
            if not submit:
                while pending:
                    yield from pending.popleft().result()
                yield from _decode_windows(batch)
            else:
                pending.append(pool.submit(_decode_windows, batch))
                if len(pending) == 3:
                    yield from pending.popleft().result()
        while pending:
            yield from pending.popleft().result()


def _can_spawn():
    entry = getattr(sys.modules.get("__main__"), "__file__", None)
    # Spawn re-imports __main__. Only the project's guarded service entry points
    # can be safely re-imported; shells and embedding scripts use the same decoder locally.
    services = COLLECTOR_DIR
    if (not entry or Path(entry).resolve() not in (services / "main.py", services / "history_service.py")
            or (os.cpu_count() or 1) < 2):
        return False
    if os.name == "nt" and Path(getattr(sys, "_base_executable", "") or "").name.lower() != "pythonw.exe":
        # A console interpreter inherits an existing console. A hidden GUI host
        # with no console can spawn safely only through its windowless interpreter.
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    return True


def _harmony_verification_rows(primary, key):
    from perfcollect.history.history_chart_cache import projection_digest
    with _CACHE_LOCK:
        body = _PROJECTIONS.get(key)
        if body is not None:
            _PROJECTIONS.move_to_end(key)
    if body is not None:
        return json.loads(body)
    digest = projection_digest()
    # Spawn only from a real, importable host entry point and only for large reports.
    if primary.stat().st_size >= _PARALLEL_MIN and _can_spawn() and _POOL_SLOT.acquire(blocking=False):
        try:
            from concurrent.futures.process import BrokenProcessPool
            try:
                return list(_remember(_parallel_rows(primary, digest), key, digest))
            except (BrokenProcessPool, OSError, MemoryError):
                digest = projection_digest()  # Some embedding hosts prohibit child processes.
        finally:
            _POOL_SLOT.release()
    events = (_harmony_evidence_row(event) for event in read_events(primary, digest=digest))
    return list(_remember(events, key, digest))


def build_report_zip(primary, temporary):
    """Write a verified archive to an empty seekable binary stream, positioned at EOF."""
    from perfcollect.history.history_chart_cache import projection_digest, report_key
    primary = Path(primary)
    if primary.is_symlink():
        raise ValueError("报告原始数据路径无效")
    primary = primary.resolve(strict=True)
    folder = primary.parent
    artifacts = tuple(_artifacts(primary))
    missing = {suffix for suffix in (".html", ".csv") if primary.with_suffix(suffix) not in artifacts}
    with primary.open(encoding="utf-8") as stream:
        head = json.loads(stream.readline(MAX_BYTES + 2))
    rows = []
    evidence = []
    key = None
    if head.get("format") == FORMAT:
        if missing:
            rows = read_report_rows(primary, verify_evidence=False)
        elif head.get("platform") == "harmonyos":
            key = report_key(primary)
            rows = _harmony_verification_rows(primary, key)
        else:
            # iOS cross-checks the original public sample against its sealed delivery.
            rows = list(read_events(primary))
        if requires_archive(rows):
            evidence, rows[0]["evidence_status"] = verified_archive(primary, rows)

    def write_file(archive, path):
        if path.is_symlink() or os.path.realpath(path) != str(path):
            raise ValueError("报告成员路径在打包期间发生变化")
        member = folder.name + "/" + path.relative_to(folder).as_posix()
        if key is not None and path == primary:
            # Verify the bytes actually written even if the source was replaced
            # between selecting its cached projection and adding the ZIP member.
            digest = projection_digest()
            info = zipfile.ZipInfo.from_file(path, member)
            info.compress_type = archive.compression
            # ZipInfo exposes this property publicly starting with Python 3.13.
            info._compresslevel = archive.compresslevel
            with path.open("rb") as source, archive.open(info, "w") as target:
                for block in iter(lambda: source.read(256 * 1024), b""):
                    digest.update(block)
                    target.write(block)
            if digest.digest() != key:
                raise ValueError("报告在打包期间发生变化")
            return
        stored = zipfile.ZIP_STORED if path.suffix in (".gz", ".zip") else None
        archive.write(path, member, compress_type=stored)

    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in artifacts:
            write_file(archive, path)
        if missing and any(row.get("event") == "session_end" for row in rows):
            from perfcollect.reports.platform_export import render_platform_html, render_report_csv
            for suffix, render in ((".html", render_platform_html), (".csv", render_report_csv)):
                if suffix in missing:
                    archive.writestr(folder.name + "/" + primary.with_suffix(suffix).name, render(rows))
        for path in evidence:
            if path.name != primary.with_suffix(".evidence.json").name:
                write_file(archive, path)
