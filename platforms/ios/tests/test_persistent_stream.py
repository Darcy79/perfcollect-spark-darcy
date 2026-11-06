"""Persistent live points, fsync refs, durable ACK, stop and bounded consumers."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
from perfcollectios.stream_evidence import compact,EvidenceSpool
from perfcollectios.stream_transport import PersistentSysmonTransport,StreamClient
from perfcollectios.transport import TransportError
from perfcollectios.stream_protocol import validate_start,PROTOCOL

PUBLIC=ROOT.parents[1]/"collector"

def transport(directory,mode="normal",*,duration=5,points=3,large=False,repeats=3):
    command=([sys.executable,"-B",str(ROOT/"tests/large_dtx_worker.py"),"548323",str(repeats),"stream"] if large else
             [sys.executable,"-B",str(ROOT/"tests/fake_stream_worker.py"),mode])
    return PersistentSysmonTransport(directory,max_points=points,duration_s=duration,execution="synthetic",
        command=command,preflight=lambda *args:{"ok":True,"execution":"synthetic"})

def records(directory):
    path=next(Path(directory).glob("*.native.jsonl"))
    rows=[json.loads(l) for l in path.read_bytes().splitlines()]
    previous=None
    for seq,row in enumerate(rows):
        digest=row["sha256"]; data={k:v for k,v in row.items() if k!="sha256"}
        assert row["seq"]==seq and row["previous_sha256"]==previous
        assert hashlib.sha256(compact(data)).hexdigest()==digest
        previous=digest
        if row["kind"]=="native_record":
            native=row["value"]
            assert hashlib.sha256(compact({k:v for k,v in native.items() if k!="encoded_record_sha256"})).hexdigest()==native["encoded_record_sha256"]
    return rows

class PersistentStreamTests(unittest.TestCase):
    def test_sidecar_corruption_and_escape_are_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            spool=EvidenceSpool(directory,"refs")
            ref=spool.append("native_record",{"value":42}); spool.close()
            client=StreamClient.__new__(StreamClient); client.root=Path(directory).resolve(); client.name=ref["file"]
            client.verify_ref(ref)
            with self.assertRaises(TransportError) as escape:
                client.verify_ref({**ref,"file":"../"+ref["file"]})
            self.assertEqual(escape.exception.code,"protocol_error")
            path=Path(directory)/ref["file"]
            raw=path.read_bytes(); path.write_bytes(b"x"+raw[1:])
            with self.assertRaises(TransportError) as corrupt: client.verify_ref(ref)
            self.assertEqual(corrupt.exception.code,"protocol_error")
            path.unlink()
            with self.assertRaises(TransportError) as missing: client.verify_ref(ref)
            self.assertEqual(missing.exception.code,"internal_error")
            self.assertTrue(missing.exception.evidence["local_io"])

    def test_sidecar_create_and_fsync_failures_are_local_not_device(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            spool=EvidenceSpool(directory,"disk")
            with self.assertRaises(TransportError) as exists: EvidenceSpool(directory,"disk")
            self.assertEqual(exists.exception.code,"protocol_error")
            with patch("perfcollectios.stream_evidence.os.fsync",side_effect=OSError(28,"disk full")):
                with self.assertRaises(TransportError) as failure: spool.append("test",{})
            self.assertEqual(failure.exception.code,"internal_error")
            self.assertEqual(failure.exception.evidence["stage"],"write_fsync")
            self.assertEqual(spool.seq,0)
            with self.assertRaises(TransportError): spool.append("test",{})
            spool.close()
            with self.assertRaises(TransportError) as creation: EvidenceSpool(Path(directory)/"missing","disk")
            self.assertEqual(creation.exception.code,"internal_error")

    def capture(self,mode="normal",*,stop_after=None,slow=False,duration=5,points=3,large=False,repeats=3):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local",prefix="live-stream-test-") as directory:
            events=[]; stop=threading.Event(); before_terminal=[]; worker_pids=[]
            t=transport(directory,mode,duration=duration,points=points,large=large,repeats=repeats)
            def emit(event):
                events.append(event)
                if event["event"]=="sample_batch":
                    spool=next(Path(directory).glob("*.native.jsonl"))
                    before_terminal.append(not any(json.loads(l)["kind"]=="terminal" for l in spool.read_bytes().splitlines()))
                    payload=json.loads(event["payload"]["raw_evidence"]["text"])
                    self.assertNotIn("native_envelope_text",payload)
                    worker_pids.append(payload["stream"]["worker_pid"])
                    if slow: time.sleep(.7)
                    if stop_after: stop.set()
                return {"durable":True}
            try: summary=IOSAdapter(t).collect(CaptureRequest("live-test","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=points),emit,stop)
            except CaptureFailure as exc: summary=exc.summary
            saved=records(directory)
            return summary,events,saved,before_terminal,worker_pids

    def test_three_points_same_worker_tap_and_first_point_before_terminal(self):
        summary,events,saved,before,pids=self.capture()
        self.assertEqual(summary["status"],"complete",summary)
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual(before,[True]*3)
        self.assertEqual(len(set(pids)),1)
        calls=saved[-1]["value"]["details"]["synthetic_sdk_calls"]
        self.assertEqual(calls.count("tap_start"),1)
        self.assertEqual(calls.count("dvt_connect"),1)
        self.assertEqual(calls.count("tap_stop"),1)
        self.assertEqual(sum(isinstance(c,list) and c[0]=="lockdown_connect" for c in calls),1)
        values=[e["payload"]["samples"][0]["metrics"]["memory.phys_footprint_bytes"]["value"] for e in events if e["event"]=="sample_batch"]
        self.assertEqual(values,[1001,1002,1003])

    def test_stop_keeps_first_durable_point_and_closes_same_tap(self):
        summary,events,saved,before,pids=self.capture(stop_after=1)
        self.assertEqual(summary["status"],"cancelled",summary)
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],1)
        self.assertEqual(saved[-1]["kind"],"terminal")
        self.assertTrue(all(c["status"]=="local_call_returned" for c in summary["stream_terminal"]["cleanup"]))

    def test_slow_durable_consumer_fails_boundedly_but_keeps_saved_point(self):
        started=time.monotonic()
        summary,events,saved,before,pids=self.capture(slow=True)
        self.assertEqual(summary["status"],"failed",summary)
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["code"],"timeout")
        self.assertLess(time.monotonic()-started,10)
        self.assertEqual(sum(e["event"]=="sample_batch" for e in events),1)

    def test_nulls_are_retained_in_sidecar_but_not_zero_filled_or_counted(self):
        summary,events,saved,before,pids=self.capture("null_first",points=2)
        self.assertEqual(summary["sample_count"],2,summary)
        values=[e["payload"]["samples"][0]["metrics"]["memory.phys_footprint_bytes"]["value"] for e in events if e["event"]=="sample_batch"]
        self.assertEqual(values,[1002,1003])
        self.assertTrue(any(r["kind"]=="native_record" and 'null' in json.dumps(r) for r in saved))

    def test_identity_change_fails_without_second_point(self):
        summary,events,saved,before,pids=self.capture("identity")
        self.assertEqual(summary["status"],"failed",summary)
        self.assertEqual(summary["code"],"target_disappeared")
        self.assertEqual(summary["sample_count"],1)

    def test_duration_ends_acquisition_without_accumulating_requested_count(self):
        summary,events,saved,before,pids=self.capture("hang",duration=1)
        self.assertEqual(summary["status"],"complete",summary)
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["termination_trigger"],"duration_limit")

    def test_actual_sdk_fragmented_large_packets_deliver_small_live_points(self):
        summary,events,saved,before,pids=self.capture(large=True)
        self.assertEqual(summary["status"],"complete",summary)
        self.assertEqual(summary["sample_count"],3)
        self.assertEqual(before,[True]*3)
        self.assertEqual(len(set(pids)),1)
        samples=[e for e in events if e["event"]=="sample_batch"]
        self.assertTrue(all(len(compact(e))<16384 for e in samples))
        self.assertTrue(any(r["kind"]=="native_record" and len(compact(r))>548323 for r in saved))

    def test_actual_sdk_slow_consumer_retains_queue_caps_and_reports_failure(self):
        summary,events,saved,before,pids=self.capture(large=True,slow=True,points=10,repeats=10)
        self.assertEqual(summary["status"],"failed",summary)
        self.assertLessEqual(summary["sample_count"],1)
        dtx=saved[-1]["value"]["dtx"]
        self.assertIn(summary["stream_terminal"]["code"],("timeout","budget_exceeded"))
        if dtx["budget_rejection"]:
            self.assertLessEqual(dtx["budget_rejection"].get("qsize",0),8)

    def test_non_durable_ack_stops_instead_of_requesting_next_point(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            events=[]
            with self.assertRaises(CaptureFailure) as ctx:
                IOSAdapter(transport(directory)).collect(CaptureRequest("no-durable","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),
                    lambda e:events.append(e) or {"accepted":True},threading.Event())
            self.assertEqual(ctx.exception.summary["code"],"emit_failed")
            self.assertEqual(ctx.exception.summary["sample_count"],0)
            self.assertEqual(sum(e["event"]=="sample_batch" for e in events),1)

    @unittest.skipUnless((PUBLIC/"platform_capture.py").is_file(),"Public receiver unavailable")
    def test_existing_public_receiver_can_fsync_read_each_point_before_stream_end(self):
        module=types.ModuleType("stream_public_capture")
        exec(compile((PUBLIC/"platform_capture.py").read_bytes(),str(PUBLIC/"platform_capture.py"),"exec"),module.__dict__)
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            path=Path(directory)/"public.jsonl"; live_counts=[]
            receiver=module.BatchReceiver(path,"public-live","ios",execution="synthetic")
            def emit(event):
                ack=receiver.emit(event)
                if event["event"]=="sample_batch":
                    current=list(module.read_events(path))
                    self.assertFalse(any(e.get("event")=="session_end" for e in current))
                    live_counts.append(sum(e.get("event")=="sample_batch" for e in current))
                return ack
            try:
                summary=IOSAdapter(transport(directory)).collect(CaptureRequest("public-live","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),emit,threading.Event())
            finally: receiver.close()
            self.assertEqual(live_counts,[1,2,3])
            self.assertEqual(summary["sample_count"],3)
            self.assertEqual(list(module.read_events(path))[-1]["event"],"session_end")

    def test_limits_reject_before_worker_creation(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            with self.assertRaises(ValueError):
                IOSAdapter(transport(directory)).collect(CaptureRequest("over","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=11),None,None)
        for points,seconds in ((121,10),(1,61)):
            with self.assertRaises(Exception):
                validate_start({"protocol":PROTOCOL,"op":"start","session_id":"invalid","device_id":"x","app_id":"x",
                    "max_points":points,"duration_s":seconds,"interval_ms":1000,"evidence_dir":"x"})
