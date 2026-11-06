import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import types
from perfcollectios import IOSAdapter,CaptureRequest
from perfcollectios.stream_transport import PersistentSysmonTransport,StreamClient
from perfcollectios.stream_cpu import CPU_KEY,cpu_metric,cpu_observation
from perfcollectios.stream_protocol import PROTOCOL
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.stream_evidence import compact

ROOT=Path(__file__).resolve().parents[1]

class StreamCPUTests(unittest.TestCase):
    def test_null_memory_first_snapshot_consumes_cpu_warmup_without_dropping_later_cpu(self):
        summary,metrics,_,_=self.capture("first_memory_null",points=2)
        self.assertEqual(summary["sample_count"],2)
        self.assertEqual([m[CPU_KEY]["value"] for m in metrics],[45.5,76.25])
    @unittest.skipUnless((ROOT.parents[1]/'collector/platform_capture.py').is_file(),"Public receiver unavailable")
    def test_existing_public_receiver_persists_cpu_and_memory_in_same_point(self):
        source=ROOT.parents[1]/'collector/platform_capture.py'
        module=types.ModuleType("cpu_public_capture")
        exec(compile(source.read_bytes(),str(source),"exec"),module.__dict__)
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            path=Path(directory)/"public.jsonl"
            receiver=module.BatchReceiver(path,"cpu-public","ios",execution="synthetic",capacity_profile="sdk_standard_paced_stream")
            transport=PersistentSysmonTransport(directory,max_points=3,duration_s=10,include_cpu=True,execution="synthetic",
                command=[sys.executable,"-B",str(ROOT/"tests/recorded_cpu_stream_worker.py"),"normal"],
                preflight=lambda *args:{"ok":True,"execution":"synthetic"})
            try:
                summary=IOSAdapter(transport).collect(CaptureRequest("cpu-public","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),receiver.emit,threading.Event())
            finally: receiver.close()
            events=list(module.read_events(path))
            metrics=[e["payload"]["samples"][0]["metrics"] for e in events if e.get("event")=="sample_batch"]
            self.assertEqual(summary["status"],"complete")
            self.assertEqual(len(metrics),3)
            self.assertTrue(all(set(m)=={"memory.phys_footprint_bytes",CPU_KEY} for m in metrics))
            self.assertEqual([m[CPU_KEY]["value"] for m in metrics],[None,45.5,76.25])
            self.assertEqual(events[-1]["payload"]["sample_count"],3)

    def test_existing_v1_point_consumer_ignores_optional_cpu_and_acks_memory(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            start={"protocol":PROTOCOL,"op":"start","session_id":"legacy-v1","device_id":"SYNTHETIC-DVT",
                "app_id":"invalid.synthetic.dvt","max_points":3,"duration_s":10,"interval_ms":1000,"evidence_dir":directory}
            client=StreamClient(start,[sys.executable,"-B",str(ROOT/"tests/recorded_cpu_stream_worker.py"),"normal"])
            memory=[]
            try:
                for seq in range(3):
                    frame=client.read_point(None,5)
                    self.assertEqual(frame["point_seq"],seq)
                    memory.append(frame["phys_footprint_bytes"])
                    # The existing v1 reader validates the full projection but
                    # consumers need not understand the additive CPU field.
                    client.acknowledge({"durable":True},threading.Event())
            finally: client.close()
            self.assertEqual(memory,[64*1024**2,65*1024**2,66*1024**2])
            self.assertEqual(client.terminal["worker_returncode"],0)

    def test_older_worker_without_cpu_metadata_is_explicitly_missing(self):
        metric=cpu_metric(None,synthetic=False,source_version="pymobiledevice3/11.32.0",timing={})
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["availability"],"unknown")
        self.assertEqual(metric["quality"],"missing")
        observation=cpu_observation({"cpuUsage":175.25},{"StartMachAbsTime":10,"EndMachAbsTime":20},first_snapshot=False)
        metric=cpu_metric(observation,synthetic=False,source_version="pymobiledevice3/11.32.0",timing={})
        self.assertEqual(metric["value"],175.25)
        self.assertEqual(metric["semantic_status"],"source_defined_unverified")
        self.assertEqual(metric["quality"],"unverified")
        self.assertEqual(metric["native_observation"]["native_window"]["end"],20)
        self.assertIsNone(metric["window"]["value"])

    def capture(self,mode="normal",*,include_cpu=True,stop_after=None,points=3):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            transport=PersistentSysmonTransport(directory,max_points=3,duration_s=10,include_cpu=include_cpu,
                execution="synthetic",command=[sys.executable,"-B",str(ROOT/"tests/recorded_cpu_stream_worker.py"),mode],
                preflight=lambda *args:{"ok":True,"execution":"synthetic"})
            events=[]; stop=threading.Event(); refs=[]
            def emit(event):
                events.append(event)
                if event["event"]=="sample_batch":
                    refs.extend(json.loads(event["payload"]["raw_evidence"]["text"])["native_evidence_ref"].values())
                    if stop_after and sum(e["event"]=="sample_batch" for e in events)==stop_after: stop.set()
                return {"durable":True}
            summary=IOSAdapter(transport).collect(CaptureRequest("cpu-test","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=points),emit,stop)
            refs.append(summary["stream_terminal"]["evidence_ref"])
            archive=verify_stream_archive(directory,"cpu-test",references=refs)
            records=[json.loads(l) for l in next(Path(directory).glob("*.native.jsonl")).read_text(encoding="utf-8").splitlines()]
            metrics=[e["payload"]["samples"][0]["metrics"] for e in events if e["event"]=="sample_batch"]
            return summary,metrics,archive,records

    def test_recorded_three_points_cpu_warmup_values_and_durable_projection_hashes(self):
        summary,metrics,archive,records=self.capture()
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],3)
        self.assertEqual(summary["stream_terminal"]["worker_returncode"],0)
        self.assertEqual([m[CPU_KEY]["value"] for m in metrics],[None,45.5,76.25])
        self.assertEqual([m["memory.phys_footprint_bytes"]["value"] for m in metrics],[64*1024**2,65*1024**2,66*1024**2])
        self.assertEqual(metrics[0][CPU_KEY]["quality"],"missing")
        for metric in metrics:
            cpu=metric[CPU_KEY]
            self.assertEqual(cpu["scale"],"percent_of_one_core")
            self.assertIsNone(cpu["window"]["value"])
            self.assertEqual(cpu["native_observation"]["native_window"]["unit"],"ticks")
            self.assertIsNone(cpu["native_observation"]["native_window"]["timebase"])
        projections=[r["value"]["projection"] for r in records if r["kind"]=="point_projection"]
        self.assertEqual([p["cpu_observation"]["native_value"] for p in projections],[None,45.5,76.25])
        self.assertEqual(archive["references_checked"],7)
        for record in records:
            self.assertEqual(hashlib.sha256(compact({k:v for k,v in record.items() if k!="sha256"})).hexdigest(),record["sha256"])

    def test_more_than_one_core_is_neither_clamped_nor_rescaled(self):
        summary,metrics,_,_=self.capture("over100")
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual([m[CPU_KEY]["value"] for m in metrics],[None,175.25,175.25])

    def test_missing_cpu_schema_retains_all_memory_points(self):
        summary,metrics,_,_=self.capture("missing_schema")
        self.assertEqual(summary["sample_count"],3)
        self.assertTrue(all(m[CPU_KEY]["availability"]=="unsupported" and m[CPU_KEY]["value"] is None for m in metrics))

    def test_later_null_is_missing_without_resetting_warmup_or_point_count(self):
        summary,metrics,_,_=self.capture("later_null")
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual([m[CPU_KEY]["native_observation"]["status"] for m in metrics],["warming_up","temporarily_unavailable","temporarily_unavailable"])

    def test_invalid_cpu_values_preserve_memory_and_original_packet(self):
        for mode in ("negative","nan","bool","string","container"):
            with self.subTest(mode=mode):
                summary,metrics,archive,records=self.capture(mode)
                self.assertEqual(summary["sample_count"],3)
                self.assertEqual([m[CPU_KEY]["value"] for m in metrics],[None,None,None])
                self.assertEqual(metrics[1][CPU_KEY]["native_observation"]["status"],"invalid_native_value")
                self.assertTrue(archive["complete"])
                self.assertTrue(any(r["kind"]=="native_record" for r in records))

    def test_default_disabled_parent_ignores_optional_cpu_fields(self):
        summary,metrics,_,records=self.capture(include_cpu=False)
        self.assertEqual(summary["status"],"complete")
        self.assertTrue(all(set(m)=={"memory.phys_footprint_bytes"} for m in metrics))
        self.assertTrue(all("cpu_observation" in r["value"]["projection"] for r in records if r["kind"]=="point_projection"))

    def test_stop_after_cpu_warmup_keeps_memory_point_and_ack(self):
        summary,metrics,archive,_=self.capture(stop_after=1)
        self.assertEqual(summary["status"],"cancelled")
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],1)
        self.assertIsNone(metrics[0][CPU_KEY]["value"])
        self.assertTrue(archive["complete"])
