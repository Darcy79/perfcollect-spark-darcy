"""Actual public bridge/receiver/live/history source + production adapter + fake worker.

Always synthetic. Public sources are compiled in memory; all output stays in this repo.
No real SDK imports, device commands, HTTP server or browser.
"""
import argparse
import ast
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import types
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.core import VERSION, EVENT_OVERHEAD
from perfcollectios.production import VersionedDvtProviderFactory
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from perfcollectios.pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport


def load_module(name, path, raw):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), module.__dict__)
    return module


def history_reader(path, raw, output):
    """Execute the actual history method and cache helper, without importing the server."""
    tree = ast.parse(raw, filename=str(path))
    nodes = [next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
             for name in ("trim_report_cache", "_load_report")]
    # The live history method now filters evidence sidecars via this pure helper.
    # Execute its actual source too; do not stub out the platform's filtering.
    nodes[:0]=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="_is_report_sidecar"]
    server = types.SimpleNamespace(output_dir=str(output), _report_lock=threading.Lock(),
             _report_cache=OrderedDict(), _report_cache_points=0,
             _report_cache_max=20, _report_cache_points_max=10000)
    scope = {"server": server, "os": os, "json": json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return lambda name: scope["_load_report"](None, name)


def run(public, output):
    # The public bridge/history now import platform_capture lazily by its real
    # name. Bind the read-only, in-memory compiled copy for this check only;
    # never import from the public checkout and create __pycache__ there.
    path=Path(public).resolve()/"collector/platform_capture.py"
    module=load_module("offline_platform_capture",path,path.read_bytes())
    bindings={"platform_capture":module}
    evidence=path.with_name("platform_evidence.py")
    if evidence.is_file(): bindings["platform_evidence"]=load_module("offline_platform_evidence",evidence,evidence.read_bytes())
    with patch.dict(sys.modules,bindings), patch.object(sys, 'path', [str(path.parent), *sys.path]), patch.object(sys, 'dont_write_bytecode', True):
        return _run(public,output,module)


def _run(public, output, capture_module):
    public = Path(public).resolve(); output = Path(output).resolve()
    if not output.is_relative_to(ROOT / "docs-local"):
        raise ValueError("Output must stay under this repository's docs-local")
    output.mkdir(parents=True, exist_ok=False)
    paths = {name: public / "collector" / (name + ".py")
             for name in ("ios_backend", "platform_capture", "platform_live", "web")}
    if (public/"collector/platform_evidence.py").is_file(): paths["platform_evidence"]=public/"collector/platform_evidence.py"
    sources = {name: path.read_bytes() for name, path in paths.items()}
    modules = {name: load_module("offline_" + name, paths[name], sources[name])
               for name in ("ios_backend", "platform_capture", "platform_live")}
    modules["platform_capture"]=capture_module
    read_history = history_reader(paths["web"], sources["web"], output)
    mode = ["normal"]; marker = [None]

    def runner():
        command = [sys.executable, str(ROOT / "tests/fake_workbench_worker.py"), mode[0]]
        if marker[0]: command.append(str(marker[0]))
        return BoundedWorkerRunner(command=command, execution="synthetic", cooperative_cancel=True,
            cooperative_grace_s=4, request_options={"interval_ms":100, "batch_size":1,
            "route_policy":"auto", "target_policy":"sysmon_observe"})

    factory = VersionedDvtProviderFactory(interval_ms=100, batch_size=1, execution="synthetic",
              runner_factory=runner, target_policy="sysmon_observe")
    adapter = IOSAdapter(SysmonFootprintTransport(factory, interval_ms=100, batch_size=1,
                         discovery_transport=PymobiledeviceTransport(runner())))
    requests = []
    def request_type(*args, **kwargs):
        requests.append(dict(kwargs))
        return CaptureRequest(*args, **kwargs)
    def interactive_request(*args, **kwargs):
        request = CaptureRequest.interactive(*args, **kwargs)
        requests.append({"request_factory":"interactive", "max_batches":request.max_batches,
                         "preflight_timeout_s":request.preflight_timeout_s,
                         "first_batch_timeout_s":request.first_batch_timeout_s,
                         "read_timeout_s":request.read_timeout_s})
        return request
    request_type.interactive = interactive_request
    backend = modules["ios_backend"].IOSBackend(adapter=adapter, request_type=request_type)
    devices = backend.devices(); serial = devices[0]["serial"]
    assert devices[0]["state"] == "discovered" and not devices[0]["performance_ready"]
    backend.prepare(serial)
    device = backend.device_info(serial)
    assert device["system_version"] == "26.0" and device["model"] == "iPhone-synthetic"
    apps = backend.apps(serial)
    assert apps["ok"] and apps["execution"] == "synthetic"
    app = apps["apps"][0]; bundle = app["app_id"]
    assert app["pkg"] == bundle and app["label_source"] == "CFBundleDisplayName"
    backend.validate_target(serial, bundle, threading.Event())
    cases = []

    def capture(name, worker_mode="normal", stop_after=None, expected="cancelled", code=None,
                event_budget=100000, interactive=False):
        if expected == "cancelled" and code is None: code = "cancelled"
        mode[0] = worker_mode
        stop = threading.Event(); events = []; projections = []
        session_id = "synthetic-" + name
        file = output / (name + ".jsonl")
        receiver = modules["platform_capture"].BatchReceiver(file, session_id, "ios",
                   execution="synthetic", device_info=device, max_events=event_budget)
        live = modules["platform_live"].LiveBatchProjection()
        marker[0] = output / (name + ".started") if worker_mode == "hang" else None
        waiter = None
        if marker[0]:
            def cancel_read():
                deadline = time.monotonic() + 6
                while not marker[0].exists() and time.monotonic() < deadline: time.sleep(.01)
                stop.set()
            waiter = threading.Thread(target=cancel_read)
            waiter.start()
        def emit(event):
            ack = receiver.emit(event)
            assert ack["durable"]
            events.append(event)
            if event["event"] == "sample_batch":
                samples = event["payload"]["samples"]
                projections.append(live.accept(samples, 0))
                if stop_after and receiver.count >= stop_after: stop.set()
            return ack
        try:
            try:
                if interactive:
                    request = CaptureRequest.interactive(session_id, serial, bundle, event_budget=event_budget)
                    summary = adapter.collect(request, emit, stop)
                else:
                    summary = backend.collect(session_id, serial, bundle, emit, stop)
            except CaptureFailure as exc:
                summary = exc.summary
        finally:
            receiver.close()
            if waiter: waiter.join(7)
        assert summary["status"] == expected and summary["code"] == code, summary
        assert receiver.ended and receiver.end_status == expected and summary["terminal_delivered"]
        stored = list(modules["platform_capture"].read_events(file))
        history = read_history(file.name)
        assert history == stored and history[1:] == events
        assert read_history(file.name) == history  # actual history cache hit
        assert len(events) <= event_budget
        rows = [sample for event in stored if event["event"] == "sample_batch"
                for sample in event["payload"]["samples"]]
        for sample in rows:
            stamp = sample["source_timestamp"]
            assert stamp["unit"] == "ns" and stamp["clock_domain"] == "host.monotonic.sysmon_observation"
            assert sample["target"]["observation_policy"] == "sysmon_observe"
            assert sample["target"]["attribution"]["mini_program_attribution"] == "unsupported"
            assert sample["target"]["attribution"]["mini_program_id"] is None
            assert sample["target"]["attribution"]["render_process_id"] is None
            metric = sample["metrics"]["memory.phys_footprint_bytes"]
            assert (metric["value"], metric["unit"], metric["scope"]) == (1048576, "bytes", "process")
            assert metric["semantic_status"] == "synthetic_only"
        for event in events:
            if event["event"] == "sample_batch":
                normalized = json.loads(event["payload"]["raw_evidence"]["text"])
                native = json.loads(normalized["native_envelope_text"])
                assert native["readiness"]["target_permissions"]["source"] == "no_debuggability_query"
                assert native["observations"][0]["row"]["Timestamp"] == 123  # never interpreted as ns
                assert "owned_rsd_close" in [c["action"] for c in native["cleanup"]]
        if worker_mode == "hang":
            evidence = next(e["payload"]["transport_evidence"] for e in events
                            if e["event"] == "diagnostic" and e["payload"].get("transport_evidence"))
            assert "owned_rsd_close" in [c["action"] for c in evidence["worker_cleanup_report"]["cleanup"]]
        if code == "permission_denied":
            evidence = next(e["payload"]["transport_evidence"] for e in events
                            if e["event"] == "diagnostic" and e["payload"].get("transport_evidence"))
            assert evidence["authorization"] == "remote_denied"
        cases.append({"case":name, "summary":summary, "samples":len(rows), "events":len(events),
                      "jsonl":file.name, "history_exact_roundtrip":True,
                      "history_cached_roundtrip":True, "live_points":len(live.points),
                      "live_time_unit":projections[-1]["platform_time_unit"] if projections else None})

    capture("host-stop", stop_after=2)
    capture("remote-denied", "denied", expected="failed", code="permission_denied")
    capture("pid-change", "pid_change", expected="failed", code="target_disappeared")
    capture("new-session-restarted", "restarted", stop_after=1)
    capture("cancel-active-read", "hang", expected="cancelled", code="cancelled")
    capture("new-session-after-stop", stop_after=1)
    capture("bounded-limit", expected="complete", event_budget=7, interactive=True)
    capture("stop-at-limit", stop_after=3, event_budget=7, interactive=True)
    assert cases[-2]["summary"]["termination_trigger"] == "batch_limit"
    assert cases[-1]["events"] == 7 and cases[-1]["summary"]["termination_trigger"] == "stop_requested"
    assert all(1 <= r["max_batches"] <= 100000 and r["read_timeout_s"] == 30
               and r["first_batch_timeout_s"] == 30 and r["preflight_timeout_s"] == 30 for r in requests)
    report = {"adapter_version":VERSION, "execution":"synthetic", "real_device_tested":False,
              "sdk_executed":False, "phone_commands":False, "browser_or_http_tested":False,
              "public_sources_sha256":{str(paths[k]):hashlib.sha256(raw).hexdigest() for k,raw in sources.items()},
              "public_sources_unchanged_during_run":all(paths[k].read_bytes() == raw for k,raw in sources.items()),
              "discovery":devices, "device_info":device, "apps":apps,
              "public_capture_requests":requests, "max_event_overhead":EVENT_OVERHEAD,
              "public_request_fits_default_receiver_budget":all(r["max_batches"] + EVENT_OVERHEAD <= 100000 for r in requests),
              "recommended_interactive_max_batches":CaptureRequest.interactive("budget", serial, bundle).max_batches,
              "cases":cases, "successful":True,
              "history_method":"actual web._load_report and trim_report_cache AST compiled without starting server"}
    (output / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-root", type=Path,
        default=Path(os.environ.get("PERFCOLLECT_PLATFORM_SOURCE", str(ROOT.parents[1]))))
    args = parser.parse_args()
    output = ROOT / "docs-local" / "workbench-offline" / uuid.uuid4().hex
    report = run(args.public_root, output)
    pointer = {"result":str(output / "result.json"), "successful":report["successful"], "cases":len(report["cases"])}
    (ROOT / "docs-local/workbench-offline-latest-20261020.json").write_text(json.dumps(pointer,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(pointer))


if __name__ == "__main__": main()
