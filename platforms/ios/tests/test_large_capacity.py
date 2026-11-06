"""Explicit finite large-message profile; no device calls or dependency changes."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios.capacity import BOUNDED_PROFILE, BOUNDED_CAPACITY, DEFAULT_CAPACITY
from perfcollectios.dtx_budget import BudgetState, bounded_fragment
from perfcollectios.first_probe import execute_probe
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.transport import TransportError
from test_production_dvt import Header
from fake_dvt_sdk import SERIAL, APP

class LargeCapacityTests(unittest.TestCase):
    def test_observed_548323_header_is_assembled_length_not_fragment_read_size(self):
        raw=bytes.fromhex("795b3d1f2000000000000a00e35d08000d00000000000000fcffffff00000000")
        class Stream:
            def __init__(self): self.reads=[]
            async def readexactly(self,n): self.reads.append(n); return raw
        for limits,allowed in ((DEFAULT_CAPACITY,False),(BOUNDED_CAPACITY,True)):
            state=BudgetState(); state.capacity=limits; stream=Stream()
            async def run(): return await bounded_fragment(stream,Header,lambda **kw:kw,int,state)
            if allowed:
                result=asyncio.run(run())
                self.assertEqual(result["data_size"],548323)
                self.assertEqual(len(result["payload"]),0)
                self.assertEqual(state.wire_bytes,32)
            else:
                with self.assertRaises(TransportError): asyncio.run(run())
            self.assertEqual(stream.reads,[32])

    def test_large_profile_still_rejects_oversized_assembly_and_body_before_read(self):
        import struct
        for size,count,index in ((BOUNDED_CAPACITY.message+1,10,0),(BOUNDED_CAPACITY.fragment+1,10,1)):
            raw=struct.pack("<IIHHIIIiI",0x1f3d5b79,32,index,count,size,13,0,-4,0)
            class Stream:
                reads=[]
                async def readexactly(self,n): self.reads.append(n); return raw
            stream=Stream(); state=BudgetState(); state.capacity=BOUNDED_CAPACITY
            with self.assertRaises(TransportError):
                asyncio.run(bounded_fragment(stream,Header,lambda **kw:kw,int,state))
            self.assertEqual(stream.reads,[32])
            self.assertFalse(state.rejection["payload_read"])

    def test_fragmented_sdk_decode_worker_ipc_normalization_events_and_base64_journal(self):
        for declared in (548323,900000):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as folder:
                def factory(sink):
                    return BoundedWorkerRunner(command=[sys.executable,"-B",str(ROOT/"tests/large_dtx_worker.py"),str(declared)],
                        execution="synthetic",cooperative_cancel=True,evidence_sink=sink,
                        request_options={"route_policy":"auto","target_policy":"sysmon_observe",
                            "sysmon_profile":BOUNDED_PROFILE,"interval_ms":1000,"batch_size":1})
                result=execute_probe(output=Path(folder)/"probe",stage="capture",device_id=SERIAL,app_id=APP,
                    max_batches=1,sysmon_profile=BOUNDED_PROFILE,execution="synthetic",runner_factory=factory,
                    environment_provider=lambda **kw:{"ok":True},overall_timeout_s=45)
                self.assertEqual(result["capture"]["sample_count"],1,result)
                records=[json.loads(l) for l in Path(result["journal_path"]).read_text(encoding="utf-8").splitlines()]
                previous=None
                for index,record in enumerate(records):
                    unhashed={k:v for k,v in record.items() if k!="sha256"}
                    self.assertEqual(record["seq"],index)
                    self.assertEqual(record["previous_sha256"],previous)
                    self.assertEqual(hashlib.sha256(json.dumps(unhashed,ensure_ascii=False,allow_nan=False,sort_keys=True,
                        separators=(",",":")).encode()).hexdigest(),record["sha256"])
                    previous=record["sha256"]
                self.assertEqual(previous,result["journal_final_sha256"])
                event=next(r["body"] for r in records if r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch")
                value=event["payload"]["samples"][0]["metrics"]["memory.phys_footprint_bytes"]["value"]
                self.assertEqual(value,1048576)
                envelope=json.loads(json.loads(event["payload"]["raw_evidence"]["text"])["native_envelope_text"])
                row=envelope["observations"][0]["row"]
                self.assertEqual(row["synthetic_declared_size"],declared)
                self.assertGreater(len(row["synthetic_padding"]),declared-2000)
                packet=envelope["native_packets"]["records"][-2]
                self.assertTrue(packet["complete"])
                self.assertEqual(dict(packet["value"]["items"])["synthetic_padding"],row["synthetic_padding"])
                unhashed={k:v for k,v in packet.items() if k!="encoded_record_sha256"}
                self.assertEqual(hashlib.sha256(json.dumps(unhashed,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()).hexdigest(),
                                 packet["encoded_record_sha256"])
                stdio=next(r["body"] for r in records if r["kind"]=="worker_stdio" and r["body"]["operation"]=="dvt_sample")
                for pipe in ("stdin","stdout","stderr"):
                    self.assertEqual(hashlib.sha256(base64.b64decode(stdio[pipe+"_base64"])).hexdigest(),stdio[pipe+"_sha256"])
                self.assertLessEqual(len(base64.b64decode(stdio["stdout_base64"])),BOUNDED_CAPACITY.ipc)
                event_bytes=len(json.dumps(event,ensure_ascii=False,separators=(",",":")).encode())
                self.assertLessEqual(event_bytes,BOUNDED_CAPACITY.event)
                if declared==900000: self.assertGreater(event_bytes,DEFAULT_CAPACITY.event)

    def test_comparison_rejects_multibatch_before_journal_or_io(self):
        with tempfile.TemporaryDirectory() as folder, patch("subprocess.Popen",side_effect=AssertionError("no worker")):
            output=Path(folder)/"blocked"
            with self.assertRaises(ValueError):
                execute_probe(output=output,stage="capture",device_id=SERIAL,app_id=APP,
                    max_batches=2,sysmon_profile=BOUNDED_PROFILE)
            self.assertFalse(output.exists())

    def test_core_large_profile_rejects_multibatch_before_preflight(self):
        from types import SimpleNamespace
        from perfcollectios import IOSAdapter, CaptureRequest
        transport=SimpleNamespace(factory=SimpleNamespace(sysmon_profile=BOUNDED_PROFILE))
        with self.assertRaises(ValueError):
            IOSAdapter(transport).collect(CaptureRequest("blocked",SERIAL,APP,max_batches=2),
                lambda event:self.fail("must not emit"),None)

    def test_pinned_assembler_enforces_shared_buffer_before_allocation(self):
        from pymobiledevice3.dtx.fragment import DTXFragment
        from pymobiledevice3.dtx.fragmenter import DTXFragmenter
        from pymobiledevice3.dtx.exceptions import DTXProtocolError
        first=DTXFragment(index=0,count=10,data_size=548323)
        with patch("pymobiledevice3.dtx.fragmenter.MAX_MESSAGE_SIZE",BOUNDED_CAPACITY.message):
            accepted=DTXFragmenter(first,0,BOUNDED_CAPACITY.assembly)
            self.assertEqual(accepted.declared_size,548323)
            with self.assertRaises(DTXProtocolError):
                DTXFragmenter(first,BOUNDED_CAPACITY.assembly-548323+1,BOUNDED_CAPACITY.assembly)
