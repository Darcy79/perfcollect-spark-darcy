import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
from perfcollectios.combined_stream import CombinedTransport
from perfcollectios.stream_archive import verify_stream_archive
ROOT=Path(__file__).resolve().parents[1]

class CombinedTests(unittest.TestCase):
    def test_combined_static_preflight_does_not_open_an_extra_dvt_parent(self):
        from unittest.mock import patch
        from perfcollectios.capacity import capacity
        self.assertEqual(capacity("sdk_sysmon_graphics_combined_30s").event,1024*1024)
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            with patch("perfcollectios.environment_check.diagnose_environment",return_value={"ok":True}),patch("subprocess.Popen",side_effect=AssertionError("no worker")):
                transport=CombinedTransport(directory)
                result=transport.preflight("context-device","context-app",threading.Event(),10)
                self.assertTrue(result["ok"])
                self.assertFalse(result["device_commands"])
                self.assertEqual(result["sysmon_visibility"],"not_tested")

    def test_phase_and_total_deadlines_are_distinct_and_preserve_other_points(self):
        result,_,_=self.run_case("enter_hang",points=96,duration=8)
        self.assertEqual(result["summary"]["code"],"timeout",result["summary"])
        self.assertIn("Graphics enter",result["summary"]["reason"])
        self.assertGreater(result["summary"]["sample_count"],0)
        self.assertLess(result["elapsed_s"],9)
        result,_,_=self.run_case(points=60,duration=2)
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        self.assertEqual(result["summary"]["termination_trigger"],"duration_limit")

    def test_source_evidence_quota_fails_before_append_and_chain_stays_valid(self):
        from perfcollectios.stream_evidence import EvidenceSpool
        from perfcollectios.transport import TransportError
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            spool=EvidenceSpool(directory,"source-quota")
            spool.append("start",{"session_id":"source-quota"})
            spool.source_kinds={"graphics_raw_event":"graphics"}; spool.source_limits={"graphics":500}
            spool.append("graphics_raw_event",{"value":0})
            count,size=spool.seq,spool.size
            with self.assertRaises(TransportError) as ctx: spool.append("graphics_raw_event",{"raw":"x"*1000})
            self.assertEqual(ctx.exception.code,"budget_exceeded")
            self.assertEqual((spool.seq,spool.size),(count,size))
            spool.append("terminal",{"terminal":{"session_id":"source-quota","status":"failed"}},footer=True); spool.close()
            self.assertTrue(verify_stream_archive(directory,"source-quota")["complete"])

    def capture(self,directory,mode="normal",*,points=12,duration=3,stop_after=None,emit_delay=0,include_gpu=False,include_network=False,network_window_s=15):
        transport=CombinedTransport(directory,max_points=points,duration_s=duration,execution="synthetic",
            command=[sys.executable,"-B",str(ROOT/"tests/fake_combined_worker.py"),mode],
            preflight=lambda *a:{"ok":True,"execution":"synthetic"},include_gpu=include_gpu,include_network=include_network,network_window_s=network_window_s)
        events=[]; refs=[]; stop=threading.Event(); arrived=[]; started=time.monotonic()
        with (Path(directory)/"events.jsonl").open("x",encoding="utf-8") as output:
            def emit(event):
                output.write(json.dumps(event,ensure_ascii=False)+"\n"); output.flush(); os.fsync(output.fileno())
                events.append(event)
                if event["event"]=="sample_batch":
                    raw=json.loads(event["payload"]["raw_evidence"]["text"])
                    refs.extend(raw["native_evidence_ref"].values())
                    arrived.append({"arrival_s":time.monotonic()-started,"source":raw["stream"]["observation_source"],
                        "point_seq":raw["stream"]["point_seq"],"stamp":event["payload"]["samples"][0]["source_timestamp"]})
                    if emit_delay: time.sleep(emit_delay)
                    if stop_after and len(arrived)>=stop_after: stop.set()
                return {"durable":True}
            try: summary=IOSAdapter(transport).collect(CaptureRequest("combined-test","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=points),emit,stop)
            except CaptureFailure as exc: summary=exc.summary
        refs.append(summary["stream_terminal"]["evidence_ref"])
        archive=verify_stream_archive(directory,"combined-test",references=refs)
        records=[json.loads(line) for line in (Path(directory)/archive["files"][0]["file"]).read_bytes().splitlines()]
        result={"summary":summary,"archive":archive,"arrivals":arrived,"elapsed_s":time.monotonic()-started,
            "footer":records[-1]["value"],"device_commands":False}
        (Path(directory)/"result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
        return result,events,records
    def run_case(self,mode="normal",**kwargs):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory: return self.capture(directory,mode,**kwargs)
    def test_single_parent_independent_updates_warmup_zero_and_ordered_ack(self):
        result,events,records=self.run_case()
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        counts=result["footer"]["details"]["combined"]["confirmed_by_source"]
        self.assertGreaterEqual(min(counts.values()),3)
        self.assertEqual(sum(counts.values()),12)
        samples=[e["payload"]["samples"][0] for e in events if e["event"]=="sample_batch"]
        gpu=[s for s in samples if s["observation_source"]=="graphics"]
        cpu=[s for s in samples if s["observation_source"]=="sysmon"]
        self.assertEqual([s["metrics"]["fps"]["value"] for s in gpu[:3]],[None,0,60])
        self.assertIsNone(cpu[0]["metrics"]["cpu.process_percent_of_core"]["value"])
        self.assertTrue(all(set(s["metrics"])=={"fps"} and s["metrics"]["fps"]["scope"]=="display" for s in gpu))
        self.assertTrue(all(len(s["metrics"])==13 and s["target"]["process_id"]==1189 for s in cpu))
        self.assertEqual([a["point_seq"] for a in result["arrivals"]],list(range(12)))
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],12)
        calls=result["footer"]["details"]["synthetic_sdk_calls"]
        for name in ("dvt_connect","owned_rsd_open","dvt_close","owned_rsd_close","graphics_create","graphics_enter","graphics_exit","tap_start","tap_stop"):
            self.assertEqual(calls.count(name),1,name)
        first_projection=next(r["seq"] for r in records if r["kind"]=="point_projection")
        self.assertLess(first_projection,records[-1]["seq"])
        self.assertLessEqual(result["footer"]["details"]["combined"]["output_queue_peak"],2)
    def test_slow_graphics_does_not_hold_sysmon_or_fill_fake_cached_values(self):
        result,events,_=self.run_case("slow_graphics",points=18,duration=5)
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        sources=[a["source"] for a in result["arrivals"]]
        self.assertTrue(any(a==b=="sysmon" for a,b in zip(sources,sources[1:])))
        self.assertGreater(sources.count("sysmon"),sources.count("graphics"))
        self.assertTrue(all(e["payload"]["samples"][0]["observation_mode"]=="metric_update" for e in events if e["event"]=="sample_batch"))
    def test_each_source_clock_is_retained_and_only_same_source_regression_fails(self):
        result,_,_=self.run_case("graphics_delayed_clock")
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        stamps=[a["stamp"]["value"] for a in result["arrivals"]]
        self.assertTrue(any(b<a for a,b in zip(stamps,stamps[1:])))
        result,_,_=self.run_case("graphics_regress")
        self.assertEqual(result["summary"]["status"],"failed")
        self.assertEqual(result["summary"]["code"],"source_time_regressed")
    def test_required_source_empty_or_early_close_never_completes(self):
        for mode,code in (("graphics_hang","source_semantics_unknown"),("graphics_close","service_unavailable"),("sysmon_close","service_unavailable")):
            result,_,_=self.run_case(mode,points=60,duration=2)
            self.assertEqual(result["summary"]["status"],"failed",result["summary"])
            self.assertEqual(result["summary"]["code"],code)
            self.assertGreater(result["summary"]["sample_count"],0)
    def test_target_death_stops_both_without_rebinding_or_discarding_points(self):
        result,_,_=self.run_case("target_dead",points=60)
        self.assertEqual(result["summary"]["code"],"target_disappeared",result["summary"])
        self.assertGreater(result["summary"]["sample_count"],0)
        self.assertEqual(result["footer"]["details"]["lifecycle_status"],"source_reported_dead")
    def test_shared_stop_cleanup_failure_and_slow_ack_are_explicit(self):
        result,_,_=self.run_case(stop_after=6)
        self.assertEqual(result["summary"]["status"],"cancelled",result["summary"])
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],6)
        result,_,_=self.run_case("cleanup_fail")
        self.assertEqual(result["summary"]["status"],"failed",result["summary"])
        self.assertEqual(result["summary"]["code"],"cleanup_failed")
        result,_,_=self.run_case(emit_delay=.7)
        self.assertEqual(result["summary"]["code"],"timeout",result["summary"])
    def test_source_point_budget_is_explicit_and_does_not_starve_silent_peer(self):
        result,_,_=self.run_case("graphics_hang",points=96,duration=30)
        self.assertEqual(result["summary"]["code"],"budget_exceeded",result["summary"])
        self.assertEqual(result["footer"]["details"]["combined"]["confirmed_by_source"]["sysmon"],64)
    def test_actual_sdk_two_channel_dispatch_is_independent(self):
        proc=subprocess.run([sys.executable,"-B",str(ROOT/"tests/combined_dtx_worker.py")],capture_output=True,text=True,encoding="utf-8",timeout=30)
        self.assertEqual(proc.returncode,0,proc.stderr)
        result=json.loads(proc.stdout)
        self.assertTrue(result["one_parent_dtx"])
        self.assertEqual(result["queue_limits"],[8,8])
        self.assertEqual(result["received"]["sysmon"],result["received"]["graphics"])

    def test_opt_in_gpu_uses_same_graphics_event_without_changing_default_route(self):
        result,events,_=self.run_case(include_gpu=True)
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        rows=[e["payload"]["samples"][0] for e in events if e["event"]=="sample_batch"]
        graph=next(row for row in rows if row["observation_source"]=="graphics")
        self.assertEqual(graph["metrics"]["gpu.device_utilization"]["value"],28)
        self.assertEqual(graph["metrics"]["gpu.tiler_utilization"]["value"],5)
        self.assertEqual(graph["metrics"]["gpu.device_utilization"]["unit"],"%")
        self.assertEqual(len(graph["metrics"]),4)
        self.assertEqual(result["footer"]["details"]["synthetic_sdk_calls"].count("graphics_create"),1)

if __name__=="__main__": unittest.main()
