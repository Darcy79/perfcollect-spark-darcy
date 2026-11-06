import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import subprocess
import struct
import os
import unittest
from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
from perfcollectios.stream_transport import PersistentSysmonTransport
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.stream_evidence import EvidenceSpool,StreamRecorder,RAW_TOTAL
from perfcollectios.dtx_budget import BudgetState,MAX_TRANSACTION_BYTES
from perfcollectios.stream_limits import MAX_SESSION_WIRE_BYTES,MAX_NATIVE_RECORDS,REFERENCE_TAIL
from perfcollectios.transport import TransportError

ROOT=Path(__file__).resolve().parents[1]
BUNDLE=ROOT.parents[1]/'collector/output/ios/20261023_145107'

@unittest.skipUnless(BUNDLE.is_dir(),"Saved full packet bundle unavailable")
class LongStreamTests(unittest.TestCase):
    def test_coalesced_start_stop_is_seen_without_waiting_for_stdin_eof(self):
        from perfcollectios.stream_protocol import PROTOCOL
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            env=os.environ.copy(); env["PYTHONPATH"]=str(ROOT/"src")
            process=subprocess.Popen([sys.executable,"-B",str(ROOT/"tests/long_stream_worker.py"),"paced"],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
            start={"protocol":PROTOCOL,"op":"start","session_id":"early-stop","device_id":"SYNTHETIC-DVT",
                "app_id":"invalid.synthetic.dvt","max_points":120,"duration_s":60,"interval_ms":1000,"evidence_dir":directory}
            try:
                process.stdin.write(json.dumps(start).encode()+b'\n{"op":"stop"}\n'); process.stdin.flush()
                self.assertEqual(process.wait(timeout=5),0)
                data=process.stdout.read(); frames=[]; offset=0
                while offset<len(data):
                    length=struct.unpack("<I",data[offset:offset+4])[0]
                    frames.append(json.loads(data[offset+4:offset+4+length])); offset+=4+length
                self.assertEqual(frames[-1]["status"],"cancelled")
                self.assertEqual(frames[-1]["worker_acknowledged_points"],0)
            finally:
                if process.poll() is None:
                    if os.name=="nt": subprocess.run(["taskkill","/PID",str(process.pid),"/T","/F"],capture_output=True,timeout=5)
                    else: process.kill()
                    process.wait(timeout=5)
                for pipe in (process.stdin,process.stdout,process.stderr): pipe.close()
    def test_120_point_boundary_validates_241_refs_with_constant_metadata_tail(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            summary,_,archive,footer,_=self.run_capture(directory,points=120)
            self.assertEqual(summary["status"],"complete",summary)
            self.assertEqual(summary["sample_count"],120)
            self.assertEqual(archive["references_checked"],241)
            self.assertLessEqual(len(footer["native_packets"]["records"]),REFERENCE_TAIL)
    def run_capture(self,directory,*,mode="fast",points=60,duration=60,stop_after=None,actual_sdk=False):
        command=([sys.executable,"-B",str(ROOT/"tests/large_dtx_worker.py"),"548323",str(points),"stream","paced"] if actual_sdk else
                 [sys.executable,"-B",str(ROOT/"tests/long_stream_worker.py"),mode])
        transport=PersistentSysmonTransport(directory,max_points=points,duration_s=duration,include_cpu=True,
            include_process_memory=True,include_process_io=True,execution="synthetic",command=command,
            preflight=lambda *a:{"ok":True,"execution":"synthetic"})
        events=[]; refs=[]; stop=threading.Event(); first_before_end=[]
        output=Path(directory)/"events.jsonl"
        with output.open("xb") as file:
            def emit(event):
                file.write(json.dumps(event,ensure_ascii=False,allow_nan=False).encode()+b"\n"); file.flush(); os.fsync(file.fileno())
                events.append(event)
                if event["event"]=="sample_batch":
                    raw=json.loads(event["payload"]["raw_evidence"]["text"])
                    refs.extend(raw["native_evidence_ref"].values())
                    # Inspect only a bounded tail. Reading/parsing the whole
                    # growing sidecar here would itself violate the ACK budget.
                    path=next(Path(directory).glob("*.native.jsonl"))
                    with path.open("rb") as evidence:
                        evidence.seek(max(0,path.stat().st_size-65536))
                        first_before_end.append(json.loads(evidence.read().splitlines()[-1])["kind"]!="terminal")
                    if stop_after and len(first_before_end)>=stop_after: stop.set()
                return {"durable":True}
            try: summary=IOSAdapter(transport).collect(CaptureRequest("long-test","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=points),emit,stop)
            except CaptureFailure as exc: summary=exc.summary
        terminal=summary.get("stream_terminal") or {}
        if terminal.get("evidence_ref"): refs.append(terminal["evidence_ref"])
        archive=verify_stream_archive(directory,"long-test",references=refs)
        path=next(Path(directory).glob("*.native.jsonl"))
        with path.open("rb") as evidence:
            evidence.seek(max(0,path.stat().st_size-512*1024))
            footer=json.loads(evidence.read().splitlines()[-1])["value"]
        return summary,events,archive,footer,first_before_end

    def test_sixty_real_packet_replays_keep_one_worker_and_bounded_reference_tail(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            summary,events,archive,footer,visible=self.run_capture(directory)
            self.assertEqual(summary["status"],"complete",summary)
            self.assertEqual(summary["sample_count"],60)
            self.assertEqual(archive["references_checked"],121)
            self.assertEqual(visible,[True]*60)
            self.assertGreater(footer["native_packets"]["total_native_records"],64)
            self.assertLessEqual(len(footer["native_packets"]["records"]),REFERENCE_TAIL)
            calls=footer["details"]["synthetic_sdk_calls"]
            self.assertEqual(calls.count("tap_start"),1); self.assertEqual(calls.count("dvt_connect"),1)
            self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],60)
            self.assertEqual(summary["stream_terminal"]["worker_returncode"],0)
            pids={json.loads(e["payload"]["raw_evidence"]["text"])["stream"]["worker_pid"] for e in events if e["event"]=="sample_batch"}
            self.assertEqual(len(pids),1)

    def test_heartbeat_count_exceeds_old_256_without_resetting_summary(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            summary,_,_,footer,_=self.run_capture(directory,mode="heartbeat")
            self.assertEqual(summary["sample_count"],60,summary)
            self.assertEqual(footer["native_packets"]["heartbeat_summary"]["count"],480)

    def test_stop_after_twelve_preserves_durable_points(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            summary,_,_,_,_=self.run_capture(directory,stop_after=12)
            self.assertEqual(summary["status"],"cancelled")
            self.assertEqual(summary["sample_count"],12)
            self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],12)

    def test_target_exit_and_source_close_have_explicit_failure_after_saved_points(self):
        for mode,code in (("target_exit","target_disappeared"),("source_close","service_unavailable")):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
                summary,_,archive,_,_=self.run_capture(directory,mode=mode)
                self.assertEqual(summary["status"],"failed",summary)
                self.assertEqual(summary["code"],code)
                self.assertEqual(summary["sample_count"],12)
                self.assertTrue(archive["complete"])

    def test_actual_sdk_twenty_large_packets_cross_old_transaction_total(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            summary,_,_,footer,_=self.run_capture(directory,points=20,actual_sdk=True)
            self.assertEqual(summary["sample_count"],20,summary)
            self.assertEqual(summary["status"],"complete",summary)
            self.assertGreater(footer["dtx"]["wire_bytes"],MAX_TRANSACTION_BYTES)
            self.assertEqual(footer["dtx"]["stream_budget"]["durable_progress"],20)

class StreamQuotaTests(unittest.TestCase):
    def test_durable_progress_resets_window_but_never_session_total(self):
        budget=BudgetState(); budget.enable_stream()
        for _ in range(20): budget.charge(1024*1024); budget.mark_durable_progress()
        self.assertEqual(budget.wire_bytes,20*1024*1024)
        self.assertEqual(budget.progress_wire_bytes,0)
        budget.wire_bytes=MAX_SESSION_WIRE_BYTES
        with self.assertRaises(TransportError): budget.charge(1)
        self.assertIsNotNone(budget.error)

    def test_no_ack_window_still_rejects_eight_mib(self):
        budget=BudgetState(); budget.enable_stream()
        with self.assertRaises(TransportError): budget.charge(MAX_TRANSACTION_BYTES+1)

    def test_sidecar_quota_reserves_footer_and_record_metadata_is_bounded(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            spool=EvidenceSpool(directory,"quota")
            recorder=StreamRecorder("sdk_standard_paced_bounded",spool)
            for index in range(100): recorder.record("sdk_packet",{"value":index})
            self.assertEqual(recorder.native_count,100)
            self.assertEqual(len(recorder.refs),REFERENCE_TAIL)
            self.assertEqual(len(recorder.packet_refs),1)
            self.assertEqual(recorder.inner.records,[])
            recorder.native_count=MAX_NATIVE_RECORDS
            with self.assertRaises(TransportError): recorder.record("sdk_packet",{})
            spool.size=RAW_TOTAL-512*1024
            with self.assertRaises(TransportError): spool.append("test",{})
            spool.append("terminal",{"terminal":{"status":"failed"}},footer=True)
            spool.close()
