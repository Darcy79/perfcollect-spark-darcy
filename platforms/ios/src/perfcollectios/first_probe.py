"""Explicit, bounded USB first-test orchestration. Construct/plan/check never query devices."""
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from datetime import datetime, timezone
import uuid

from .core import CaptureRequest, CaptureFailure, IOSAdapter, VERSION
from .environment_check import diagnose_environment
from .pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
from .production import VersionedDvtProviderFactory
from .sysmon_footprint import SysmonFootprintTransport
from .projection import app_info
from .transport import TransportError
from .sysmon_profiles import validate_probe_profile
from .capacity import capacity, WINDOW_PROFILE, WINDOW_MAX_BATCHES

STAGES = ("discover", "trust", "apps", "services", "target", "capture", "all")


def plan():
    return {"adapter_version":VERSION, "mode":"plan", "device_commands":False,
        "stages":list(STAGES), "default_stage":"all", "execute_requires":"explicit --execute; selected device/app IDs where required",
        "defaults":{"overall_timeout_s":180, "worker_timeout_s":30, "max_batches":3, "interval_ms":1000, "native_cpu_probe":False, "sysmon_profile":"minimal"},
        "sdk_standard_comparison":{"explicit":True, "stage":"capture", "max_batches":1,
            "native_cpu_probe":False, "schema":"full advertised process/system; CPU may be present in raw only", "automatic_fallback":False},
        "sdk_standard_paced_comparison":{"explicit":True, "stage":"capture", "max_batches":1,
            "native_cpu_probe":False, "change":"only ur=interval_ms after verifying SDK factory config",
            "device_validated":False, "automatic_fallback":False},
        "sdk_standard_paced_bounded_comparison":{"explicit":True,"stage":"capture","max_batches":1,
            "native_cpu_probe":False,"device_validated":False,"automatic_fallback":False,
            "capacity":capacity("sdk_standard_paced_bounded").describe()},
        "bounded_window":{"profile":WINDOW_PROFILE,"explicit":True,"stage":"capture",
            "max_batches":WINDOW_MAX_BATCHES,"samples_per_batch":1,"worker_reuse":False,
            "cadence":"requested interval only; worker reopen gaps retained","automatic_retry":False},
        "metrics":[{"key":"memory.phys_footprint_bytes", "unit":"bytes", "scope":"process", "device_validated":False}],
        "native_cpu":{"field":"cpuUsage", "schema_gated":True, "normalized_metric":False,
                      "warmup":"retain first Processes frame; do not publish its CPU value"},
        "frequency":"requested interval only; actual cadence/window unknown", "mini_program_attribution":"unsupported",
        "automatic_actions":[], "forbidden_actions":["pair","launch/restart app","mount/download DDI","admin tunnel fallback","firewall/network changes"]}


class Journal:
    def __init__(self, output, profile="minimal"):
        self.capacity = capacity(profile)
        self.output = Path(output).resolve()
        if any(p.lower() in (".git", ".codex", ".agents", ".aws") for p in self.output.parts):
            raise ValueError("Restricted output directory")
        self.output.mkdir(parents=True, exist_ok=False)
        self.stream = (self.output / "evidence.jsonl").open("xb")
        self.seq = self.size = 0
        self.previous = None

    def write(self, kind, body):
        record = {"seq":self.seq, "kind":kind, "host_monotonic_ns":time.monotonic_ns(),
                  "utc":datetime.now(timezone.utc).isoformat(), "previous_sha256":self.previous, "body":body}
        raw = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",",":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest(); record["sha256"] = digest
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",",":")).encode("utf-8") + b"\n"
        if len(encoded) > self.capacity.journal_record or self.size + len(encoded) > self.capacity.journal_total:
            raise TransportError("budget_exceeded", "Probe evidence budget exceeded; no silent truncation")
        self.stream.write(encoded); self.stream.flush(); os.fsync(self.stream.fileno())
        self.previous = digest; self.seq += 1; self.size += len(encoded)


def execute_probe(*, output, stage="all", device_id=None, app_id=None, stop_event=None,
                  max_batches=3, interval_ms=1000, overall_timeout_s=180,
                  native_cpu_probe=False, sysmon_profile="minimal",
                  runner_factory=None, execution="device_capture", environment_provider=diagnose_environment):
    """Explicit I/O entry. Injected synthetic mode requires a fake runner factory."""
    if stage not in STAGES: raise ValueError("Unknown stage")
    if stage != "discover" and not device_id: raise ValueError("Selected device_id required")
    if stage in ("target","capture","all") and not app_id: raise ValueError("Selected app_id required")
    if type(max_batches) is not int or not 1 <= max_batches <= 10: raise ValueError("First-test max_batches must be 1..10")
    if type(interval_ms) is not int or not 100 <= interval_ms <= 60000: raise ValueError("Invalid interval")
    if type(native_cpu_probe) is not bool: raise ValueError("native_cpu_probe must be bool")
    validate_probe_profile(sysmon_profile,stage,max_batches,native_cpu_probe)
    if type(overall_timeout_s) not in (int,float) or not 1 <= overall_timeout_s <= 600: raise ValueError("Invalid overall deadline")
    if execution not in ("device_capture","synthetic") or (execution == "synthetic" and runner_factory is None):
        raise ValueError("Synthetic mode requires explicit fake runner")
    stop = stop_event if stop_event is not None else threading.Event()
    journal = Journal(output,sysmon_profile); deadline = time.monotonic() + overall_timeout_s
    results = []; current = "environment"; capture_summary = None; worker_operations = []
    def raw_sink(body): journal.write("worker_stdio", body)
    def runner():
        inner = runner_factory(raw_sink) if runner_factory else BoundedWorkerRunner(
            execution=execution, cooperative_cancel=True, cooperative_grace_s=4, evidence_sink=raw_sink,
            request_options={"route_policy":"auto", "target_policy":"sysmon_observe",
                             "interval_ms":interval_ms, "batch_size":1, "native_cpu_probe":native_cpu_probe,
                             "sysmon_profile":sysmon_profile})
        class DeadlineRunner:
            def run(self, operation, serial, bundle, token, timeout_s):
                remaining = deadline - time.monotonic()
                if remaining <= 0: raise TransportError("timeout", "Probe overall deadline expired", evidence={"gate":"overall_deadline"})
                worker_operations.append(operation)
                return inner.run(operation, serial, bundle, token, min(timeout_s, remaining))
        return DeadlineRunner()
    factory = VersionedDvtProviderFactory(interval_ms=interval_ms, batch_size=1, runner_factory=runner,
               execution=execution, target_policy="sysmon_observe", native_cpu_probe=native_cpu_probe, sysmon_profile=sysmon_profile)
    adapter = IOSAdapter(SysmonFootprintTransport(factory, interval_ms=interval_ms, batch_size=1))
    def run_stage(name, action):
        nonlocal current
        current = name
        if stop.is_set(): raise TransportError("cancelled", "Stop requested before stage")
        journal.write("stage_start", {"stage":name})
        result = action()
        journal.write("stage_result", {"stage":name, "result":result})
        results.append({"stage":name, "ok":result.get("ok",True)})
        if result.get("ok") is False:
            raise TransportError(result.get("code","tool_unavailable" if name == "environment" else "internal_error"),
                                 result.get("reason","Static environment blocked" if name == "environment" else "Stage failed"), evidence=result.get("evidence"))
        return result
    status = "complete"; error = None
    try:
        journal.write("probe_start", {"plan":plan(), "execution":execution, "selected_device":device_id,
              "selected_app":app_id, "overall_timeout_s":overall_timeout_s, "max_batches":max_batches,
              "interval_ms":interval_ms, "native_cpu_probe":native_cpu_probe, "sysmon_profile":sysmon_profile,
              "session_id":"first-probe-"+uuid.uuid4().hex})
        env = run_stage("environment", lambda: environment_provider(additional_requirements=("openpyxl",)))
        if stage in ("discover","all"):
            def discover():
                data = runner().run("discover", None, None, stop, 10)
                return {"ok":True, **data["data"], "performance_ready":False}
            found = run_stage("discover", discover)
            if stage == "all" and device_id not in {d.get("device_id") for d in found["devices"]}:
                raise TransportError("device_unavailable", "Selected device absent from USB discovery")
        if stage in ("trust","all"):
            run_stage("trust", lambda: {"ok":True, **runner().run("trust_status", device_id, None, stop, 15)["data"]})
        if stage in ("apps","all"):
            def apps():
                reply = runner().run("apps", device_id, None, stop, 15)
                lookup = reply["data"]["lookup_result"]
                return {"ok":True, "device":reply["data"]["device"], "apps":[app_info(k,v,execution) for k,v in lookup.items()]}
            available = run_stage("apps", apps)
            if stage == "all" and app_id not in {a["app_id"] for a in available["apps"]}:
                raise TransportError("target_disappeared", "Selected bundle absent from visible User Lookup")
        if stage in ("services","all"):
            run_stage("services", lambda: adapter.preflight(device_id, None, stop, 30))
        if stage in ("target","all"):
            run_stage("target", lambda: adapter.preflight(device_id, app_id, stop, 30))
        if stage in ("capture","all"):
            def collect():
                nonlocal capture_summary
                def emit(event):
                    journal.write("adapter_event", event)
                    return {"durable":True}
                capture_summary = adapter.collect(CaptureRequest("first-probe-"+uuid.uuid4().hex,
                    device_id, app_id, max_batches=max_batches, preflight_timeout_s=30,
                    first_batch_timeout_s=30, read_timeout_s=30), emit, stop)
                return {"ok":capture_summary["status"] != "failed", **capture_summary}
            run_stage("capture", collect)
            if capture_summary["status"] == "cancelled": status = "cancelled"
    except Exception as exc:
        if isinstance(exc, CaptureFailure):
            capture_summary = exc.summary
            error = {"code":exc.summary["code"], "reason":str(exc)}
        else:
            error = {"code":exc.code if isinstance(exc,TransportError) else "internal_error", "reason":str(exc),
                     "evidence":getattr(exc,"evidence",None)}
        status = "cancelled" if error["code"] == "cancelled" else "failed"
        journal.write("stage_failure", {"stage":current, **error})
    finally:
        summary = {"adapter_version":VERSION, "execution":execution, "status":status, "stage":current,
                   "output_dir":str(journal.output), "journal_path":str(journal.output / "evidence.jsonl"),
                   "error":error, "stages":results, "capture":capture_summary,
                   "sysmon_profile":sysmon_profile,
                   "device_commands_requested":execution == "device_capture" and bool(worker_operations),
                   "worker_operations_requested":worker_operations, "real_device_acceptance":False,
                   "mini_program_attribution":"unsupported", "remote_cleanup":"unknown"}
        try:
            journal.write("probe_end", summary)
            summary["journal_final_sha256"] = journal.previous
            summary["journal_records"] = journal.seq
            (journal.output / "summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        finally: journal.stream.close()
    return summary
