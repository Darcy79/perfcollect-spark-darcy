"""Rebuild portable offline event fixtures. Never imports a phone SDK."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import CaptureRequest, CaptureFailure, IOSAdapter
from perfcollectios.synthetic import SyntheticTransport, DEVICE, APP

OUT = ROOT / "fixtures/synthetic"
SESSION = "ios-offline-i2"


def build(data):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fixture.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        events = []
        adapter = IOSAdapter(SyntheticTransport(path, clock=lambda: (1000000000, "2026-10-17T00:00:00+00:00")))
        try:
            adapter.collect(CaptureRequest(SESSION, DEVICE, APP),
                            lambda e: events.append(e) or {"accepted": True}, threading.Event())
        except CaptureFailure:
            pass  # Expected failing fixture still contains diagnostic and terminal.
        return events


def main():
    normal = json.loads((OUT / "normal.json").read_text(encoding="utf-8"))
    cases = {}
    cases["normal_missing"] = (build(normal), 5, "complete", None)
    twenty = copy.deepcopy(normal)
    twenty["batches"] = [{"samples": [{"time": i, "footprint_bytes": 1048576 + i * 4096}
                                        for i in range(start, start + 10)]} for start in (0, 10)]
    cases["twenty_samples"] = (build(twenty), 20, "complete", None)
    ten = copy.deepcopy(twenty); ten["batches"] = ten["batches"][:1]
    base = build(ten)
    cases["ten_samples"] = (base, 10, "complete", None)
    retried = copy.deepcopy(base)
    retried.insert(3, copy.deepcopy(retried[2]))
    cases["same_event_retry"] = (retried, 10, "complete", None)
    reused = copy.deepcopy(base[:3]); reused.append(copy.deepcopy(base[2])); reused[-1]["event_seq"] = 3
    cases["new_seq_reused_batch_rejected"] = (reused, 10, None, "duplicate/invalid batch ID")
    conflict = copy.deepcopy(base[:3]); conflict.append(copy.deepcopy(base[2]))
    conflict[-1]["payload"]["host_received_monotonic_ns"] += 1
    cases["same_seq_conflict_rejected"] = (conflict, 10, None, "same event ID with different content")
    regressed = copy.deepcopy(twenty)
    regressed["batches"][1]["samples"][1]["time"] = -1
    cases["source_regression_failed"] = (build(regressed), 10, "failed", None)
    late_fail = copy.deepcopy(ten)
    late_fail["batches"].append({"error": "permission_denied", "reason": "synthetic second batch failure"})
    cases["later_batch_failed"] = (build(late_fail), 10, "failed", None)
    first_fail = copy.deepcopy(ten)
    first_fail["batches"] = [{"error": "tool_unavailable", "reason": "synthetic tool unavailable"}]
    cases["first_batch_failed"] = (build(first_fail), 0, "failed", None)
    manifest = {"provenance": "synthetic", "session_id": SESSION, "platform": "ios", "cases": []}
    for name, (events, count, status, error) in cases.items():
        filename = name + ".events.jsonl"
        (OUT / filename).write_text("".join(json.dumps(e, ensure_ascii=False, sort_keys=True, allow_nan=False,
                                                     separators=(",", ":")) + "\n" for e in events), encoding="utf-8")
        manifest["cases"].append({"file": filename, "expected_samples": count, "expected_status": status,
                                  "expected_error_contains": error})
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
