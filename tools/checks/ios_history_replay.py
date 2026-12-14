"""Developer-only comparison of native and SDK projections of locally retained Sysmon DATA."""
import base64
from collections import Counter
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import zipfile


ROOT = Path(__file__).resolve().parents[2]
REPORTS = ROOT / "collector/output/ios"
MANIFEST_GLOB = "*/ios-continuous/source/continuous/manifest.json"
INDEX = "raw-window-index.json"
MAX_RECORD = 8 << 20


class ReplayError(ValueError):
    """Only static diagnostic messages from this verifier may be logged."""


def _require(ok, reason):
    if not ok:
        raise ReplayError(reason)


def _file(folder, name):
    path = folder / name
    _require(path.resolve().is_relative_to(folder.resolve()), "Evidence outside report")
    return path


def _json(path):
    _require(path.stat().st_size <= MAX_RECORD, "Oversized metadata")
    return json.loads(path.read_bytes())


def _rows(stream):
    while line := stream.readline(MAX_RECORD + 1):
        _require(len(line) <= MAX_RECORD, "Oversized record")
        yield json.loads(line)


def _packet(stream, entry, size):
    start, length = entry["offset"], entry["length"]
    _require(type(start) is int and type(length) is int and start >= 0
             and 0 < length <= MAX_RECORD and start + length <= size, "Invalid packet range")
    stream.seek(start)
    raw = stream.read(length)
    _require(len(raw) == length and hashlib.sha256(raw).hexdigest() == entry["sha256"],
             "Packet hash mismatch")
    return raw


def _targets(stream, run_id, targets):
    for row in _rows(stream):
        _require(row["source"] == "sysmon" and row["run_id"] == run_id, "Foreign projection")
        seq = row["source_seq"]
        pid = row["sample"]["target"]["process_id"]
        _require(type(seq) is int and seq >= 0 and type(pid) is int and pid > 0
                 and targets.setdefault(seq, pid) == pid,
                 "Missing or conflicting process identity")


def _window(folder):
    index = _json(_file(folder, INDEX))
    path = _file(folder, "raw-window.bin")
    size = path.stat().st_size
    _require(index["format"] == "ios-raw-window-v2" and size == index["physical_bytes"]
             and size <= index["capacity_bytes"] <= 32 << 20 and len(index["entries"]) <= 4096,
             "Invalid raw window")
    with path.open("rb") as stream:
        for item in index["entries"]:
            if item["source"] == "sysmon" and item["kind"] == "data":
                yield item["source_seq"], _packet(stream, item, size)


def _legacy(segment, run_id, totals):
    """Older unbundled reports may contain either original bytes or only decoded fields."""
    path = _file(segment, "native-packets.jsonl")
    size = path.stat().st_size
    with path.open("rb") as stream, _file(segment, "payloads.jsonl").open("rb") as index:
        for item in _rows(index):
            if item["kind"] != "data":
                continue
            ref = item["native_ref"]
            _require(ref["source"] == "sysmon" and ref["file"] == path.name
                     and ref["run_id"] == run_id and ref["segment_id"] == int(segment.name)
                     and ref["source_seq"] == item["source_seq"], "Invalid native reference")
            value = json.loads(_packet(stream, ref, size))["decoded_payload"]
            if value.get("$type") != "bytes":
                totals["decoded_only"] += 1
                continue
            yield item["source_seq"], base64.b64decode(value["base64"], validate=True)


def _compare(wire, pid):
    # Import only in the iOS test interpreter. Share the SDK reference used by fixture tests.
    from test_sysmon_compact import CompactSysmon, _decode_packet, encode, reduced

    original = _decode_packet("data", wire)
    rows = original if isinstance(original, list) else [original]
    _require(rows and all(isinstance(row, dict) for row in rows), "Malformed Sysmon rows")
    processes = [row["Processes"] for row in rows if row.get("Processes")]
    if pid is None:
        # The decoder requires a filter even for system packets. Select no process
        # when the report has no projection for this exact source sequence.
        pid = (1 << 32) - 1
        _require(all(pid not in group and str(pid) not in group for group in processes),
                 "Unbound filter is not empty")
        kind = "unbound_system_only" if processes else "system"
    else:
        present = any(pid in group or str(pid) in group for group in processes)
        kind = "process" if present else "target_absent"
    decoder = CompactSysmon([pid])
    actual = decoder.project(wire)
    _require(actual is not None and decoder.native_packets == 1 and not decoder.fallback_packets,
             "Native decoder unavailable or fell back")
    _require(encode(actual) == encode(reduced(original, [pid])), "Sysmon projection differs from SDK")
    return kind


def replay(folder, compare=_compare):
    manifest = _json(_file(folder, "manifest.json"))
    run_id = manifest["run_id"]
    totals = Counter()
    targets = {}
    bundled = _file(folder, "segments.zip")
    segments = _file(folder, "segments/sysmon")
    compact = (folder / INDEX).is_file()
    with (zipfile.ZipFile(bundled) if bundled.is_file() else nullcontext()) as archive:
        if archive:
            _require(compact, "Bundled report has no raw index")
            names = [n for n in archive.namelist() if re.fullmatch(r"sysmon/\d+/projections\.jsonl", n)]
        else:
            names = [p for p in segments.glob("*/projections.jsonl") if p.parent.name.isdigit()]
        # Scan newest segments first; the compact raw window normally covers only the last one.
        packets = {}
        if compact:
            for seq, wire in _window(folder):
                _require(type(seq) is int and seq >= 0 and seq not in packets,
                         "Invalid or duplicate packet sequence")
                packets[seq] = wire
        else:
            _require(not (folder / "raw-window.bin").exists(), "Raw window has no index")
        if compact and not packets:
            return totals
        for name in sorted(names, reverse=True):
            if archive:
                _require(archive.getinfo(name).file_size <= 128 << 20, "Oversized projection segment")
                source = archive.open(name)
            else:
                source = _file(segments, name.relative_to(segments)).open("rb")
            with source:
                _targets(source, run_id, targets)
            if compact and targets and min(targets) <= min(packets):
                break
    if not compact:
        for path in sorted(segments.glob("*/native-packets.jsonl")):
            segment = _file(segments, path.parent.name)
            for seq, wire in _legacy(segment, run_id, totals):
                totals[compare(wire, targets.get(seq))] += 1
    else:
        for seq, wire in packets.items():
            totals[compare(wire, targets.get(seq))] += 1
    return totals


def main():
    from perfcollect.storage.run_lock import is_run_active

    totals = Counter()
    for manifest in sorted(REPORTS.glob(MANIFEST_GLOB)):
        stamp = manifest.parents[3].name[-15:]
        if not re.fullmatch(r"\d{8}_\d{6}", stamp):
            stamp = "undated"
        try:
            _require(manifest.resolve().is_relative_to(REPORTS.resolve()), "Report link")
            if ((stamp != "undated" and is_run_active(REPORTS.parent, stamp, "ios"))
                    or _json(manifest).get("status") not in {"completed", "failed", "stopped", "degraded"}):
                totals["active_or_unfinished"] += 1
                continue
            counts = replay(manifest.parent)
        except Exception as error:
            # Never dump SDK payloads, device labels or process identifiers into logs.
            detail = str(error) if isinstance(error, ReplayError) else type(error).__name__
            raise RuntimeError(f"Local iOS replay {stamp} failed ({detail})") from None
        totals.update(counts)
        verified = sum(counts.values()) - counts["decoded_only"]
        totals["packets"] += verified
        totals["verified_reports" if verified else "no_raw_data"] += 1
    print(json.dumps(totals, sort_keys=True))


if __name__ == "__main__":
    main()
