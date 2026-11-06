"""Analyze an explicitly referenced nested V3 metadata segment, read-only."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectios.frame_trace_v3_metadata import V3MetadataError, V3MetadataLimits, parse_v3_metadata

SCHEMA = "perfcollectios-frame-trace-probe-v1"
MAX_JSON_BYTES = 4 * 1024**2
MAX_CHUNKS = 4096
MAX_CHUNK_LINE = 64 * 1024


def _sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json(path):
    if path.stat().st_size > MAX_JSON_BYTES:
        raise V3MetadataError("budget_exceeded", "JSON artifact exceeds byte budget")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise V3MetadataError("malformed", "Invalid JSON artifact", {"file": path.name}) from exc


def _source_hashes(directory):
    return {path.name: {"bytes": path.stat().st_size, "sha256": _sha(path)}
            for path in sorted(directory.iterdir()) if path.is_file()}


def _verify_manifest(directory, manifest, hashes):
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise V3MetadataError("unsupported", "Evidence is not frame-trace-probe-v1")
    rows = manifest.get("files")
    if not isinstance(rows, list):
        raise V3MetadataError("malformed", "manifest.files must be a list")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("file")) is not str \
                or Path(row["file"]).name != row["file"] or row["file"] in seen:
            raise V3MetadataError("malformed", "Invalid or duplicate manifest file row")
        seen.add(row["file"])
        actual = hashes.get(row["file"])
        if actual is None or actual["bytes"] != row.get("bytes") or actual["sha256"] != row.get("sha256"):
            raise V3MetadataError("malformed", "Manifest size/SHA mismatch", {"file": row["file"]})
    if not {"trace.bin", "chunks.jsonl"} <= seen:
        raise V3MetadataError("malformed", "Manifest lacks trace or chunk index")


def _verify_chunks(directory, hashes):
    rows = []
    with (directory / "chunks.jsonl").open("rb") as stream:
        for seq, line in enumerate(stream):
            if seq >= MAX_CHUNKS or len(line) > MAX_CHUNK_LINE:
                raise V3MetadataError("budget_exceeded", "Chunk index budget exceeded")
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError) as exc:
                raise V3MetadataError("malformed", "Invalid chunk JSON", {"seq": seq}) from exc
            rows.append(row)
    offset = 0
    for seq, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("seq") != seq or row.get("offset") != offset \
                or type(row.get("length")) is not int or row["length"] < 0 \
                or type(row.get("sha256")) is not str:
            raise V3MetadataError("malformed", "Chunk sequence/offset/length is invalid", {"seq": seq})
        offset += row["length"]
    if offset != hashes["trace.bin"]["bytes"]:
        raise V3MetadataError("malformed", "Chunks do not cover trace.bin exactly")
    with (directory / "trace.bin").open("rb") as stream:
        for row in rows:
            raw = stream.read(row["length"])
            if len(raw) != row["length"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
                raise V3MetadataError("malformed", "Chunk SHA mismatch", {"seq": row["seq"]})
        if stream.read(1):
            raise V3MetadataError("malformed", "Unindexed trace tail")
    return rows


def analyze_reference(directory, output, *, offset, length, sha256, chunk_seq, limits=None):
    directory, output = Path(directory), Path(output)
    if output.exists():
        raise FileExistsError("Output directory must not exist: " + str(output))
    if output.resolve() == directory.resolve() or directory.resolve() in output.resolve().parents:
        raise ValueError("Output must be outside the read-only evidence directory")
    for name, value in (("offset", offset), ("length", length), ("chunk_seq", chunk_seq)):
        if type(value) is not int or value < 0 or value > 2**63 - 1:
            raise V3MetadataError("malformed", "Reference integer outside int64 range", {"field": name})
    before = _source_hashes(directory)
    manifest = _json(directory / "manifest.json")
    _verify_manifest(directory, manifest, before)
    chunks = _verify_chunks(directory, before)
    if chunk_seq >= len(chunks):
        raise V3MetadataError("malformed", "Referenced chunk_seq is outside the index")
    chunk = chunks[chunk_seq]
    if offset < chunk["offset"] or offset + length < offset \
            or offset + length > chunk["offset"] + chunk["length"]:
        raise V3MetadataError("malformed", "Referenced V3 range is not contained in its chunk",
                              {"chunk_seq": chunk_seq})
    with (directory / "trace.bin").open("rb") as stream:
        stream.seek(offset)
        blob = stream.read(length)
    if len(blob) != length:
        raise V3MetadataError("malformed", "Referenced V3 range is truncated")
    raw_ref = {"file": "trace.bin", "offset": offset, "length": length, "sha256": sha256,
               "chunk_seq": chunk_seq, "chunk_sha256": chunk["sha256"]}
    wall, cpu = time.perf_counter_ns(), time.process_time_ns()
    tracemalloc.start()
    try:
        metadata = parse_v3_metadata(blob, raw_ref=raw_ref, limits=limits)
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    after = _source_hashes(directory)
    if before != after:
        raise V3MetadataError("malformed", "Source files changed during read-only analysis")
    report = {"schema": "perfcollectios-frame-v3-metadata-analysis-v1",
              "device_commands": False, "network_calls": False, "source_files_unchanged": True,
              "source_files": before, "chunk_index": {"count": len(chunks), "all_hashes_verified": True},
              "metadata": metadata,
              "host_parse_cost": {"wall_time_ns": time.perf_counter_ns() - wall,
                                  "cpu_time_ns": time.process_time_ns() - cpu,
                                  "python_allocated_current_bytes": current,
                                  "python_allocated_peak_bytes": peak,
                                  "method": "perf_counter_ns/process_time_ns/tracemalloc around pure parse only; not process RSS or phone cost"}}
    encoded = (json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > 1024 * 1024:
        raise V3MetadataError("budget_exceeded", "Analysis output exceeds 1MiB")
    output.mkdir(parents=True, exist_ok=False)
    with (output / "analysis.json").open("xb") as stream:
        stream.write(encoded)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--offset", type=int, required=True, help="Physical trace.bin offset")
    parser.add_argument("--length", type=int, required=True)
    parser.add_argument("--sha256", required=True, help="Expected SHA256 of the independent segment")
    parser.add_argument("--chunk-seq", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        report = analyze_reference(args.evidence, args.output, offset=args.offset, length=args.length,
                                   sha256=args.sha256, chunk_seq=args.chunk_seq)
    except (V3MetadataError, OSError, ValueError) as exc:
        error = exc.as_dict() if isinstance(exc, V3MetadataError) else {
            "status": "malformed", "error": str(exc), "evidence": {}}
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 2
    metadata = report["metadata"]
    print(json.dumps({"status": metadata["status"], "events_decoded": metadata["events_decoded"],
                      "event_payloads_present": metadata["event_payloads_present"],
                      "generic_v3_event_support": False, "source_files_unchanged": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
