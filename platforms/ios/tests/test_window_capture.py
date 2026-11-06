"""Finite multi-point lifecycle over fresh synthetic workers; no device calls."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.capacity import WINDOW_PROFILE, WINDOW_CAPACITY, BOUNDED_CAPACITY
from perfcollectios.first_probe import execute_probe
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.production import VersionedDvtProviderFactory
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from fake_dvt_sdk import SERIAL, APP

class Runner:
    def __init__(self,sink=None,change_identity=False):
        self.sink=sink; self.operations=[]; self.change_identity=change_identity
    def run(self,operation,device,app,stop,timeout):
        mode="restarted" if self.change_identity and self.operations.count("dvt_sample")>=1 else "standard"
        self.operations.append(operation)
        runner=BoundedWorkerRunner(command=[sys.executable,"-B",str(ROOT/"tests/fake_workbench_worker.py"),mode],
            execution="synthetic",cooperative_cancel=True,evidence_sink=self.sink,
            request_options={"route_policy":"auto","target_policy":"sysmon_observe","batch_size":1,
                "interval_ms":1000,"sysmon_profile":WINDOW_PROFILE})
        return runner.run(operation,device,app,stop,timeout)

def adapter(runner):
    factory=VersionedDvtProviderFactory(execution="synthetic",target_policy="sysmon_observe",
        sysmon_profile=WINDOW_PROFILE,runner_factory=lambda:runner)
    return IOSAdapter(SysmonFootprintTransport(factory))

class WindowCaptureTests(unittest.TestCase):
    def test_three_points_are_three_closed_workers_with_separate_complete_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            runners=[]
            def factory(sink):
                runner=Runner(sink); runners.append(runner); return runner
            result=execute_probe(output=Path(folder)/"window",stage="capture",device_id=SERIAL,app_id=APP,
                max_batches=3,interval_ms=1000,overall_timeout_s=120,sysmon_profile=WINDOW_PROFILE,
                execution="synthetic",runner_factory=factory,environment_provider=lambda **kw:{"ok":True})
            self.assertEqual(result["capture"]["sample_count"],3,result)
            self.assertEqual(result["capture"]["batch_count"],3)
            self.assertEqual(result["capture"]["termination_trigger"],"batch_limit")
            records=[json.loads(l) for l in Path(result["journal_path"]).read_text(encoding="utf-8").splitlines()]
            batches=[r["body"] for r in records if r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch"]
            self.assertEqual(len(batches),3)
            stamps=[]
            for event in batches:
                self.assertEqual(len(event["payload"]["samples"]),1)
                native=json.loads(json.loads(event["payload"]["raw_evidence"]["text"])["native_envelope_text"])
                self.assertEqual(len(native["observations"]),1)
                self.assertTrue(all(c["status"]=="local_call_returned" for c in native["cleanup"]))
                stamps.append(native["observations"][0]["host_observed_monotonic_ns"])
                sample=event["payload"]["samples"][0]
                self.assertEqual(list(sample["metrics"]),["memory.phys_footprint_bytes"])
            self.assertEqual(stamps,sorted(stamps))
            self.assertEqual(result["worker_operations_requested"],["dvt_preflight"]+["dvt_sample"]*3)
            stdio=[r for r in records if r["kind"]=="worker_stdio" and r["body"]["operation"]=="dvt_sample"]
            self.assertEqual(len(stdio),3)
            for index,event in enumerate(batches):
                prior=[r for r in records if r["seq"]<next(x["seq"] for x in records if x["body"]==event)]
                self.assertEqual(sum(r in prior for r in stdio),index+1)

    def test_stop_after_first_point_prevents_second_worker_and_retains_point(self):
        runner=Runner(); stop=threading.Event(); events=[]
        def emit(event):
            events.append(event)
            if event["event"]=="sample_batch": stop.set()
            return {"accepted":True}
        result=adapter(runner).collect(CaptureRequest("stop-window",SERIAL,APP,max_batches=3),emit,stop)
        self.assertEqual(result["sample_count"],1)
        self.assertEqual(result["status"],"cancelled")
        self.assertEqual(result["termination_trigger"],"stop_requested")
        self.assertEqual(runner.operations.count("dvt_sample"),1)
        self.assertEqual(events[-1]["event"],"session_end")

    def test_identity_change_stops_window_without_admitting_second_point(self):
        runner=Runner(change_identity=True); events=[]
        with self.assertRaises(CaptureFailure) as ctx:
            adapter(runner).collect(CaptureRequest("identity-window",SERIAL,APP,max_batches=3),
                lambda e:events.append(e) or {"accepted":True},threading.Event())
        self.assertEqual(ctx.exception.summary["code"],"target_disappeared")
        self.assertEqual(ctx.exception.summary["sample_count"],1)
        self.assertEqual(runner.operations.count("dvt_sample"),2)
        self.assertEqual(sum(e["event"]=="sample_batch" for e in events),1)

    def test_window_limit_blocked_before_io_and_only_total_journal_changes(self):
        self.assertEqual({k:v for k,v in WINDOW_CAPACITY.describe().items() if k!="journal_total"},
                         {k:v for k,v in BOUNDED_CAPACITY.describe().items() if k!="journal_total"})
        with tempfile.TemporaryDirectory() as folder, patch("subprocess.Popen",side_effect=AssertionError("no child")):
            path=Path(folder)/"blocked"
            with self.assertRaises(ValueError):
                execute_probe(output=path,stage="capture",device_id=SERIAL,app_id=APP,
                    max_batches=4,sysmon_profile=WINDOW_PROFILE)
            self.assertFalse(path.exists())
            fake=SimpleNamespace(factory=SimpleNamespace(sysmon_profile=WINDOW_PROFILE))
            with self.assertRaises(ValueError):
                IOSAdapter(fake).collect(CaptureRequest("blocked",SERIAL,APP,max_batches=4),None,None)
