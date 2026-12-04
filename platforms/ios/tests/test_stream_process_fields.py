import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from perfcollectios import IOSAdapter,CaptureRequest
from perfcollectios.stream_transport import PersistentSysmonTransport
from perfcollectios.stream_cpu import CPU_KEY
from perfcollectios.stream_process_fields import MEMORY_FIELDS,IO_FIELDS,ProcessActivity,process_metrics
from perfcollectios.stream_archive import verify_stream_archive

ROOT=Path(__file__).resolve().parents[1]
FIXTURE=json.loads((ROOT/"fixtures/synthetic/process_fields.json").read_text(encoding="utf-8"))

class ProcessActivityTests(unittest.TestCase):
    read_key = "io.process_disk_read_bytes_per_second"
    write_key = "io.process_disk_write_bytes_per_second"

    def setUp(self):
        self.activity = ProcessActivity()

    def observe(self, age, start, end, read, write, *, missing=False, instance=100, threads=9):
        return self.activity.observe(
            {"pid": 42, "diskBytesRead": read, "diskBytesWritten": write, "threadCount": threads},
            {"process_age_ns": age, "native_window": {"start": start, "end": end}},
            {"native_ref": {"source_seq": end}}, {"startAbsTime": instance}, 1000, missing=missing)

    def test_rates_use_device_dt_and_reset_only_the_affected_direction(self):
        points = [
            self.observe(1_000_000_000, 0, 50, 10, 100),
            self.observe(2_250_000_000, 51, 100, 135, 100),
            self.observe(3_000_000_000, 101, 150, 1, 175, threads=True),
            self.observe(4_000_000_000, 151, 200, 11, None),
            self.observe(5_000_000_000, 201, 250, 21, 200),
        ]
        self.assertEqual([(row[self.read_key]["value"], row[self.write_key]["value"]) for row, _ in points],
                         [(None, None), (100, 0), (None, 100), (10, None), (10, None)])
        second, prior = points[1]
        self.assertEqual(second[self.read_key]["measurement_window"]["value"], 1.25)
        self.assertEqual(prior, {"source_seq": 50})
        self.assertEqual((second["process.thread_count"]["value"], second["process.thread_count"]["unit"]), (9, "count"))
        bad_thread = points[2][0]["process.thread_count"]
        self.assertEqual((bad_thread["value"], bad_thread["availability"]), (None, "unknown"))

    def test_gap_window_discontinuity_late_snapshot_and_new_instance_keep_null(self):
        self.observe(1_000_000_000, 0, 50, 10, 100)
        for age, start, end, gap, instance in (
            (2_000_000_000, 51, 100, True, 100),
            (3_000_000_000, 110, 150, False, 100),
            (6_000_000_000, 151, 200, False, 100),
            (7_000_000_000, 201, 250, False, 101),
        ):
            point, prior = self.observe(age, start, end, age, age, missing=gap, instance=instance)
            self.assertIsNone(point[self.read_key]["value"])
            self.assertIsNone(point[self.write_key]["value"])
            self.assertIsNone(prior)
            self.assertEqual(point["process.thread_count"]["value"], 9)

    def test_older_device_without_optional_fields_reports_unsupported(self):
        point, prior = self.activity.observe({"pid": 42}, {"process_age_ns": None, "native_window": {
            "start": None, "end": None}}, {"native_ref": {}}, None, 1000)
        self.assertTrue(all(metric["availability"] == "unsupported" for metric in point.values()))
        self.assertIsNone(prior)


class ProcessFieldTests(unittest.TestCase):
    def capture(self,mode="normal",*,memory=True,io=True,cpu=True,stop_after=None,public=False):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            events=[]; stop=threading.Event(); receiver=None
            if public:
                path=ROOT.parents[1]/'collector/platform_capture.py'
                module=types.ModuleType("process_fields_public")
                exec(compile(path.read_bytes(),str(path),"exec"),module.__dict__)
                report=Path(directory)/"public.jsonl"
                receiver=module.BatchReceiver(report,"fields","ios",execution="synthetic",capacity_profile="sdk_standard_paced_stream")
            def emit(event):
                events.append(event)
                ack=receiver.emit(event) if receiver else {"durable":True}
                if event["event"]=="sample_batch" and stop_after: stop.set()
                return ack
            transport=PersistentSysmonTransport(directory,max_points=3,duration_s=10,execution="synthetic",
                include_cpu=cpu,include_process_memory=memory,include_process_io=io,
                command=[sys.executable,"-B",str(ROOT/"tests/recorded_cpu_stream_worker.py"),mode],
                preflight=lambda *args:{"ok":True,"execution":"synthetic"})
            try: summary=IOSAdapter(transport).collect(CaptureRequest("fields","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),emit,stop)
            finally:
                if receiver: receiver.close()
            refs=[]; metrics=[]; pids=[]
            for event in events:
                if event["event"]!="sample_batch": continue
                raw=json.loads(event["payload"]["raw_evidence"]["text"])
                refs.extend(raw["native_evidence_ref"].values()); pids.append(raw["stream"]["worker_pid"])
                metrics.append(event["payload"]["samples"][0]["metrics"])
            refs.append(summary["stream_terminal"]["evidence_ref"])
            verified=verify_stream_archive(directory,"fields",references=refs)
            rows=[json.loads(l) for l in next(Path(directory).glob("*.native.jsonl")).read_text(encoding="utf-8").splitlines()]
            if public:
                saved=list(module.read_events(report))
                self.assertEqual(sum(e.get("event")=="sample_batch" for e in saved),summary["sample_count"])
                self.assertEqual(saved[-1]["payload"]["status"],summary["status"])
            return summary,metrics,verified,rows,pids

    def test_recorded_memory_and_disk_bytes_match_all_native_rows(self):
        summary,metrics,archive,records,pids=self.capture()
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual(len(set(pids)),1)
        self.assertEqual(summary["stream_terminal"]["worker_returncode"],0)
        for fixture,metric in zip(FIXTURE["rows"],metrics):
            raw=dict(zip(FIXTURE["process_attributes"],fixture["values"]))
            self.assertEqual(len(metric),13)  # footprint + CPU + nine memory + two disk
            for field,key,_,statistic in MEMORY_FIELDS+IO_FIELDS:
                self.assertEqual(metric[key]["value"],raw[field])
                self.assertEqual(metric[key]["unit"],"bytes")
                self.assertEqual(metric[key]["scope"],"process")
                self.assertEqual(metric[key]["statistic"],statistic)
                self.assertIsNone(metric[key]["window"]["value"])
                self.assertEqual(metric[key]["native_window"]["unit"],"ticks")
            self.assertGreater(metric["memory.virtual_bytes"]["value"],400_000_000_000)
            self.assertEqual(metric["memory.wired_bytes"]["value"],0)
        self.assertIsNone(metrics[0][CPU_KEY]["value"])
        self.assertEqual(archive["references_checked"],7)
        self.assertTrue(all("process_observation" in r["value"]["projection"] for r in records if r["kind"]=="point_projection"))

    def test_optional_groups_remain_independent(self):
        for memory,io,expected in ((False,False,1),(True,False,10),(False,True,3)):
            with self.subTest(memory=memory,io=io):
                summary,metrics,_,_,_=self.capture(memory=memory,io=io,cpu=False)
                self.assertEqual(summary["sample_count"],3)
                self.assertTrue(all(len(m)==expected and CPU_KEY not in m for m in metrics))
        self.assertEqual(process_metrics({"format":"future"},include_memory=False,include_io=False,synthetic=True,source_version="fixture",timing={}),{})

    def test_missing_schema_is_not_zero_and_other_fields_continue(self):
        summary,metrics,_,_,_=self.capture("missing_extra_schema")
        self.assertEqual(summary["sample_count"],3)
        for metric in metrics:
            for key in ("memory.resident_bytes","io.process_disk_read_bytes"):
                self.assertIsNone(metric[key]["value"])
                self.assertEqual(metric[key]["availability"],"unsupported")
            self.assertEqual(metric["memory.virtual_bytes"]["availability"],"supported")

    def test_null_and_invalid_extra_fields_do_not_drop_memory_or_cpu(self):
        for mode in ("extra_null","extra_invalid"):
            with self.subTest(mode=mode):
                summary,metrics,archive,_,_=self.capture(mode)
                self.assertEqual(summary["sample_count"],3)
                self.assertEqual(metrics[1][CPU_KEY]["value"],45.5)
                self.assertTrue(archive["complete"])
                for metric in metrics:
                    self.assertIsNone(metric["memory.resident_bytes"]["value"])
                    self.assertIsNone(metric["io.process_disk_read_bytes"]["value"])
                    self.assertEqual(metric["memory.resident_bytes"]["quality"],"missing")

    def test_disk_counter_decrease_is_not_fabricated_into_a_rate(self):
        summary,metrics,_,_,_=self.capture("io_decrease")
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual([m["io.process_disk_read_bytes"]["value"] for m in metrics],[1000,500,333])
        self.assertTrue(all(m["io.process_disk_read_bytes"]["counter_reset_boundary"]=="unknown" for m in metrics))
        self.assertTrue(all(m["io.process_disk_read_bytes"]["unit"]=="bytes" for m in metrics))

    def test_stop_ack_retains_first_memory_and_all_extra_values(self):
        summary,metrics,archive,_,_=self.capture(stop_after=1)
        self.assertEqual(summary["status"],"cancelled")
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],1)
        self.assertEqual(len(metrics[0]),13)
        self.assertTrue(archive["complete"])

    @unittest.skipUnless((ROOT.parents[1]/'collector/platform_capture.py').is_file(),"Public receiver unavailable")
    def test_public_receiver_preserves_combined_fields_and_history(self):
        summary,metrics,_,_,_=self.capture(public=True)
        self.assertEqual(summary["status"],"complete")
        self.assertTrue(all(len(m)==13 for m in metrics))

    def test_legacy_observation_and_real_provenance_are_explicit(self):
        metrics=process_metrics(None,include_memory=True,include_io=True,synthetic=False,source_version="pymobiledevice3/11.32.0",timing={})
        self.assertEqual(len(metrics),11)
        self.assertTrue(all(m["quality"]=="missing" and m["availability"]=="unknown" for m in metrics.values()))
        self.assertTrue(all(m["semantic_status"]=="source_defined_unverified" for m in metrics.values()))

    def test_group_flags_are_strict_booleans_and_default_disabled(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            kwargs={"execution":"synthetic","preflight":lambda *args:{"ok":True}}
            transport=PersistentSysmonTransport(directory,**kwargs)
            self.assertFalse(transport.include_process_memory)
            self.assertFalse(transport.include_process_io)
            self.assertEqual(len(transport.describe()["metrics"]),1)
            for flag in ("include_process_memory","include_process_io"):
                with self.assertRaises(ValueError): PersistentSysmonTransport(directory,**kwargs,**{flag:1})
