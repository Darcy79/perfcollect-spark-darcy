"""Hand-authored synthetic protocol/realtime fixtures; never invokes an SDK."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from perfcollectios.sysmon_replay import SysmonReplayFactory

OUT = ROOT / "fixtures/synthetic/sysmon"
DEVICE, APP, SESSION = "SYNTHETIC-SYSMON", "invalid.synthetic.sysmon", "ios-sysmon-offline"


def packet(start, count, hz, *, gap_ns=0):
    period = 1000000000 // hz
    observed = [{"host_observed_monotonic_ns": 1000000000 + i * period + gap_ns,
                 "row": {"Processes": {"42": [42, "synthetic-instance", 1048576 + i * 4096]},
                         "Timestamp": {"value": i, "unit": "unknown", "reason": "Invented opaque fixture field; not device evidence"}}}
                for i in range(start, start + count)]
    return {"format": "perfcollectios-sysmon-envelope-v1", "provenance": "synthetic",
            "process_attributes": ["pid", "uniqueID", "physFootprint"],
            "binding": {"device_id": DEVICE, "app_id": APP, "pid": 42, "method": "ProcessControl.bundle_to_pid_snapshot",
                        "reason": "Synthetic binding, not actual SDK result"},
            "observations": observed, "host_received_monotonic_ns": observed[-1]["host_observed_monotonic_ns"] + 5000000,
            "host_received_utc": "2026-10-17T00:00:00+00:00"}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    specifications = [
        ("default_1hz", 1, 1, [packet(i, 1, 1) for i in range(3)], "complete"),
        ("1hz_batch10", 1, 10, [packet(0, 10, 1)], "complete"),
        ("4hz_batches", 4, 4, [packet(0, 4, 4), packet(4, 4, 4), packet(8, 2, 4)], "complete"),
        ("10hz_burst10", 10, 10, [packet(0, 10, 10)], "complete"),
        ("mixed_10hz_1hz", 10, 10, [packet(0, 10, 10), packet(10, 10, 10)], "complete"),
        ("host_gap", 4, 4, [packet(0, 4, 4), packet(4, 4, 4, gap_ns=2000000000)], "complete"),
        ("disconnected", 4, 4, [packet(0, 4, 4), {"error": "device_unavailable"}], "failed"),
        ("cancelled", 10, 10, [packet(0, 10, 10), {"action": "cancel"}], "cancelled"),
        ("out_of_order", 4, 4, [packet(0, 4, 4), packet(0, 4, 4)], "failed"),
    ]
    manifest = {"provenance": "synthetic", "session_id": SESSION, "platform": "ios", "real_device_support": False,
                "native_sdk_evidence": False, "highest_declared_real_hz": None, "cases": []}
    for name, hz, size, packets, expected in specifications:
        fixture = {"format": "perfcollectios-sysmon-replay-v1", "provenance": "synthetic", "device_id": DEVICE,
                   "app_id": APP, "requested_hz": hz, "batch_size": size, "packets": packets,
                   "notice": "Hand-authored protocol fixture; no actual SDK/phone data or frequency validation"}
        path = OUT / (name + ".input.json")
        path.write_text(json.dumps(fixture, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        events = []
        adapter = IOSAdapter(SysmonFootprintTransport(SysmonReplayFactory(path), interval_ms=1000 // hz, batch_size=size))
        try:
            adapter.collect(CaptureRequest(SESSION, DEVICE, APP), lambda e: events.append(e) or {"accepted": True}, threading.Event())
        except CaptureFailure:
            pass
        if name == "mixed_10hz_1hz":
            for event in events:
                if event["event"] != "sample_batch":
                    continue
                for row in event["payload"]["samples"]:
                    ordinal = row["sequence"]["adapter_observation_seq"]
                    metric = copy.deepcopy(row["metrics"]["memory.phys_footprint_bytes"])
                    metric.update(value=7 if ordinal % 10 == 0 else None, unit="count", scope="synthetic.slow_probe",
                                  display_name="Synthetic slow probe", availability="supported" if ordinal % 10 == 0 else "temporarily_unavailable",
                                  quality="synthetic" if ordinal % 10 == 0 else "missing",
                                  reason="Independent 1Hz synthetic probe" if ordinal % 10 == 0 else "not scheduled at this fast tick; no carry-forward/interpolation")
                    metric["sampling"] = {"requested_interval_ns": 1000000000, "effective_interval_ns": None,
                                          "source_interval_ns": None, "reason": "synthetic independent schedule", "interpolated": False}
                    row["metrics"]["synthetic.slow_probe"] = metric
                raw = json.loads(event["payload"]["raw_evidence"]["text"])
                raw["samples"] = copy.deepcopy(event["payload"]["samples"])
                raw["auxiliary_metrics_provenance"] = "synthetic independent replay layer; not native sysmontap attributes"
                text = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
                event["payload"]["raw_evidence"].update(text=text, sha256=hashlib.sha256(text.encode()).hexdigest())
        filename = name + ".events.jsonl"
        (OUT / filename).write_text("".join(json.dumps(e, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n" for e in events), encoding="utf-8")
        batches = [e["payload"] for e in events if e["event"] == "sample_batch"]
        manifest["cases"].append({"file": filename, "input": path.name, "requested_hz": hz, "batch_limit": size,
                                  "expected_status": expected, "expected_samples": sum(len(b["samples"]) for b in batches),
                                  "first_observation_to_delivery_ns": [b["batch_timing"]["first_observation_to_delivery_ns"] for b in batches]})
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
