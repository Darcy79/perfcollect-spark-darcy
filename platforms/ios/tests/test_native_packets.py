import ast
import asyncio
import base64
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any, AsyncGenerator
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios.native_packets import NativePackets, encode_native, MAX_NATIVE_BYTES, MAX_HEARTBEATS, iter_packet_rows
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.sdk_contract import contract
from perfcollectios.transport import TransportError
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.production import VersionedDvtProviderFactory
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from fake_dvt_sdk import SERIAL, APP

class NativePacketTests(unittest.TestCase):
    def test_heartbeats_have_independent_summary_and_both_main_limits_leave_room_for_target(self):
        recorder=NativePackets()
        packets=iter([{"k":8,"heart":i} for i in range(100)]+[{"Processes":{42:[42,123]}}])
        class Channel:
            async def receive_plist(self):
                packet=next(packets); recorder.record("sdk_packet",packet); return packet
        async def exercise():
            row=await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),recorder))
            self.assertEqual(row["Processes"][42],[42,123])
        with patch("perfcollectios.native_packets.time.monotonic_ns",side_effect=range(102)):
            asyncio.run(exercise())
        records=recorder.snapshot()["records"]
        self.assertEqual(len(records),2)
        summary=recorder.snapshot()["heartbeat_summary"]
        self.assertEqual(summary["count"],100)
        self.assertFalse(summary["raw_history_retained"])
        self.assertEqual(summary["first"]["sdk_packet_index"],0)
        self.assertEqual(summary["last"]["sdk_packet_index"],99)
        chain=bytes(32)
        for i in range(100):
            item={"sdk_packet_index":i,"phase":"tap_start","host_monotonic_ns":i,"packet":{"k":8,"heart":i}}
            raw=json.dumps(item,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":")).encode()
            chain=hashlib.sha256(chain+raw).digest()
        self.assertEqual(summary["chain_sha256"],chain.hex())
        self.assertLessEqual(recorder.snapshot()["encoded_bytes"],MAX_NATIVE_BYTES)
        for entry in records:
            unhashed={k:v for k,v in entry.items() if k!="encoded_record_sha256"}
            digest=hashlib.sha256(json.dumps(unhashed,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()).hexdigest()
            self.assertEqual(entry["encoded_record_sha256"],digest)

    def test_observed_k1024_notice_is_preserved_without_interpreting_as_a_sample(self):
        recorder=NativePackets()
        packets=iter([{"k":1024},{"Processes":{42:[42,123]}}])
        class Channel:
            async def receive_plist(self):
                packet=next(packets); recorder.record("sdk_packet",packet); return packet
        async def exercise():
            row=await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),recorder))
            self.assertIn("Processes",row)
        asyncio.run(exercise())
        notice=next(r for r in recorder.snapshot()["records"] if "classification" in r)
        self.assertEqual(notice["classification"]["meaning"],"unknown")
        packet={"k":1024,"extra":1}
        recorder=NativePackets()
        class BadChannel:
            async def receive_plist(self): recorder.record("sdk_packet",packet); return packet
        async def reject():
            with self.assertRaises(TransportError):
                await anext(iter_packet_rows(SimpleNamespace(channel=BadChannel()),recorder))
        asyncio.run(reject())
    def test_device_observed_heartbeat_then_synthetic_row_retains_controls_without_sample_inflation(self):
        result,_=self.run_worker("observed_heartbeat")
        self.assertIsInstance(result,dict,result)
        envelope=result["data"]["envelope"]
        self.assertEqual(len(envelope["observations"]),1)
        self.assertEqual(envelope["observations"][0]["row"]["Processes"]["42"][1],1048576)
        records=envelope["native_packets"]["records"]
        packets=[r for r in records if r["kind"]=="sdk_packet"]
        self.assertEqual(len(packets),2)
        self.assertEqual(dict(packets[0]["value"]["items"]),{"k":0,"tv":65536})
        self.assertEqual(envelope["native_packets"]["heartbeat_summary"]["count"],1)
        self.assertEqual(envelope["native_packets"]["heartbeat_summary"]["first"]["packet"]["k"],8)

    def test_unreviewed_heartbeat_variants_are_rejected(self):
        variants=[{"k":8,"heart":-1},{"k":8,"heart":True},{"k":7,"heart":1},
                  {"k":"8","heart":1},{"k":8,"heart":1,"extra":1}]
        for packet in variants:
            recorder=NativePackets()
            class Channel:
                async def receive_plist(self): recorder.record("sdk_packet",packet); return packet
            async def exercise():
                with self.assertRaises(TransportError) as ctx:
                    await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),recorder))
                self.assertEqual(ctx.exception.code,"protocol_error")
            asyncio.run(exercise())
        result,_=self.run_worker("invalid_heartbeat")
        self.assertIsInstance(result,TransportError)
        self.assertEqual(result.code,"protocol_error")

    def test_heartbeat_only_stream_remains_bounded_and_never_yields_a_sample(self):
        recorder=NativePackets()
        class Channel:
            async def receive_plist(self):
                packet={"k":8,"heart":85960216840}
                recorder.record("sdk_packet",packet)
                return packet
        async def exercise():
            with self.assertRaises(TransportError) as ctx:
                await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),recorder))
            self.assertEqual(ctx.exception.code,"budget_exceeded")
        asyncio.run(exercise())
        self.assertEqual(recorder.snapshot()["records"],[])
        self.assertEqual(recorder.snapshot()["heartbeat_summary"]["count"],MAX_HEARTBEATS+1)
        self.assertTrue(recorder.snapshot()["heartbeat_summary"]["limit_exceeded"])

    def test_heartbeat_wait_preserves_phase_deadline_and_cancellation(self):
        from perfcollectios.timeouts import Stages
        async def exercise(cancel):
            recorder=NativePackets()
            class Channel:
                async def receive_plist(self):
                    if recorder.sdk_packets_seen >= 80: await asyncio.Event().wait()
                    packet={"k":8,"heart":recorder.sdk_packets_seen}
                    recorder.record("sdk_packet",packet)
                    return packet
            iterator=iter_packet_rows(SimpleNamespace(channel=Channel()),recorder)
            stages=Stages({"timeout_policy":{"first_sample":.02}})
            stages.enter("first_sample")
            task=asyncio.create_task(stages.run(anext(iterator)))
            if cancel:
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError): await task
            else:
                with self.assertRaises(TransportError) as ctx: await task
                self.assertEqual(ctx.exception.code,"timeout")
            self.assertEqual(recorder.heartbeat_summary["count"],80)
            await iterator.aclose()
        asyncio.run(exercise(False))
        asyncio.run(exercise(True))

    def test_non_heartbeat_packet_guard_still_rejects_without_relying_on_record_hook(self):
        class Channel:
            async def receive_plist(self): return {"k":1024}
        async def exercise():
            with self.assertRaises(TransportError) as ctx:
                await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),NativePackets()))
            self.assertEqual(ctx.exception.code,"budget_exceeded")
            self.assertIn("non-heartbeat",str(ctx.exception))
        asyncio.run(exercise())

    def test_packet_path_reaches_memory_only_normalizer_and_failed_batch_admits_nothing(self):
        for mode, expected in (("dict",1),("mixed",0)):
            runner=lambda:BoundedWorkerRunner(command=[sys.executable,str(ROOT/"tests/fake_packet_worker.py"),mode],
                execution="synthetic",cooperative_cancel=True,
                request_options={"route_policy":"auto","target_policy":"sysmon_observe","batch_size":1,
                                 "sysmon_profile":"sdk_standard"})
            factory=VersionedDvtProviderFactory(runner_factory=runner,execution="synthetic",
                        sysmon_profile="sdk_standard",target_policy="sysmon_observe")
            adapter=IOSAdapter(SysmonFootprintTransport(factory))
            events=[]
            try:
                summary=adapter.collect(CaptureRequest("packet-"+mode,SERIAL,APP,max_batches=1),
                                        lambda e:events.append(e) or {"accepted":True},threading.Event())
            except CaptureFailure as exc:
                if expected: raise
                summary=exc.summary
            self.assertEqual(summary["sample_count"],expected,summary)
            samples=[e for e in events if e["event"]=="sample_batch"]
            self.assertEqual(len(samples),expected)
            if expected:
                self.assertEqual(list(samples[0]["payload"]["samples"][0]["metrics"]),["memory.phys_footprint_bytes"])

    def run_worker(self,mode):
        records=[]
        runner=BoundedWorkerRunner(command=[sys.executable,str(ROOT/"tests/fake_packet_worker.py"),mode],
            execution="synthetic",cooperative_cancel=True,evidence_sink=records.append,
            request_options={"route_policy":"auto","target_policy":"sysmon_observe","batch_size":1,
                             "sysmon_profile":"sdk_standard"})
        try:
            result=runner.run("dvt_sample",SERIAL,APP,threading.Event(),5)
            return result,records
        except TransportError as exc:
            return exc,records

    def test_single_dict_and_batch_list_retain_enter_packet_and_complete_sample(self):
        for mode in ("dict","list"):
            with self.subTest(mode=mode):
                result,stdio=self.run_worker(mode)
                self.assertIsInstance(result,dict,result)
                envelope=result["data"]["envelope"]
                self.assertEqual(envelope["observations"][0]["row"]["Processes"]["42"][1],1048576)
                packets=envelope["native_packets"]["records"]
                received=[p for p in packets if p["kind"]=="sdk_packet"]
                self.assertEqual(received[0]["phase"],"tap_start")
                self.assertEqual(received[0]["value"],[])
                self.assertEqual(received[1]["phase"],"first_sample")
                self.assertTrue(all(p["complete"] for p in packets))
                self.assertEqual(received[1]["python_type"],"builtins.dict" if mode=="dict" else "builtins.list")
                self.assertTrue(stdio)

    def test_malformed_packet_and_later_item_fail_before_sample_with_full_response(self):
        for mode in ("mixed","scalar","control"):
            with self.subTest(mode=mode):
                result,stdio=self.run_worker(mode)
                self.assertIsInstance(result,TransportError)
                self.assertEqual(result.code,"protocol_error")
                evidence=result.evidence
                packets=evidence["native_packets"]["records"]
                self.assertTrue(any(p["kind"]=="sdk_packet" and p["phase"]=="first_sample" for p in packets))
                raw=json.loads(base64.b64decode(stdio[0]["stdout_base64"]))
                self.assertFalse(raw["ok"])
                self.assertNotIn("envelope",raw)
                self.assertFalse(evidence["cleanup_failed"])
                if mode=="mixed":
                    self.assertEqual(evidence["item_index"],1)
                    self.assertIn("unknown-item",json.dumps(packets))

    def test_secret_values_are_redacted_and_block_admission(self):
        result,stdio=self.run_worker("secret")
        self.assertIsInstance(result,TransportError)
        self.assertEqual(result.code,"protocol_error")
        text=base64.b64decode(stdio[0]["stdout_base64"]).decode()
        self.assertNotIn("MUST-NOT-APPEAR-IN-EVIDENCE",text)
        self.assertIn("secret_key_redacted",text)

    def test_tagged_values_preserve_map_key_types_and_bytes_without_repr(self):
        encoded,omissions=encode_native({42:b"abc","42":(None,float("nan"))})
        self.assertEqual(omissions,[])
        self.assertEqual(encoded["items"][0],[42,{"$type":"bytes","base64":"YWJj"}])
        self.assertEqual(encoded["items"][1][0],"42")
        self.assertEqual(encoded["items"][1][1]["$type"],"tuple")
        class Unknown:
            def __repr__(self): raise AssertionError("must not repr unknown objects")
        recorder=NativePackets()
        with self.assertRaises(TransportError): recorder.record("sdk_packet",Unknown())
        self.assertFalse(recorder.snapshot()["records"][0]["complete"])

    def test_array_subclass_requires_explicit_registration_and_preserves_type_and_values(self):
        class RegisteredArray(list): pass
        value=RegisteredArray([1,{"field":RegisteredArray([2,3])}])
        recorder=NativePackets()
        with self.assertRaises(TransportError): recorder.record("sdk_packet",value)
        recorder=NativePackets()
        recorder.sequence_types=(list,tuple,RegisteredArray)
        recorder.record("sdk_packet",value)
        entry=recorder.snapshot()["records"][0]
        self.assertTrue(entry["complete"])
        self.assertEqual(entry["value"]["$type"],"list_subclass")
        self.assertEqual(entry["value"]["items"][0],1)
        self.assertEqual(entry["value"]["items"][1]["items"][0][1]["items"],[2,3])

    def test_evidence_limit_is_explicit_failure_not_partial_success(self):
        recorder=NativePackets()
        with self.assertRaises(TransportError) as ctx:
            recorder.record("sdk_packet","x"*(MAX_NATIVE_BYTES+1))
        self.assertEqual(ctx.exception.code,"budget_exceeded")
        entry=recorder.snapshot()["records"][0]
        self.assertFalse(entry["complete"])
        self.assertTrue(entry["payload_omitted"])
        self.assertNotIn("value",entry)
        recorder=NativePackets()
        for _ in range(64): recorder.record("item",{})
        with self.assertRaises(TransportError): recorder.record("item",{})
        self.assertEqual(len(recorder.snapshot()["records"]),65)

    def test_empty_batches_are_explicit_control_and_unknown_mapping_is_not_skipped(self):
        recorder=NativePackets()
        data=iter([[],{"unknown":1}])
        class Channel:
            async def receive_plist(self):
                packet=next(data); recorder.record("sdk_packet",packet); return packet
        async def exercise():
            with self.assertRaises(TransportError): await anext(iter_packet_rows(SimpleNamespace(channel=Channel()),recorder))
        asyncio.run(exercise())
        self.assertTrue(any(p.get("classification",{}).get("schema")=="empty_batch" for p in recorder.snapshot()["records"]))

    def test_pinned_sdk_iterator_flattens_single_dict_into_keys_in_synthetic_replay(self):
        try: dist=importlib.metadata.distribution("pymobiledevice3")
        except importlib.metadata.PackageNotFoundError: self.skipTest("Pinned SDK source unavailable")
        if dist.version!="11.32.0": self.skipTest("Pinned SDK source unavailable")
        raw=Path(dist.locate_file("pymobiledevice3/services/dvt/instruments/tap.py")).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),contract()["modules"]["pymobiledevice3.services.dvt.instruments.tap"]["sha256"])
        cls=next(c for c in ast.parse(raw).body if isinstance(c,ast.ClassDef) and c.name=="Tap")
        method=next(m for m in cls.body if isinstance(m,ast.AsyncFunctionDef) and m.name=="__aiter__")
        ns={"AsyncGenerator":AsyncGenerator,"Any":Any}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),"<pinned-Tap-iterator>","exec"),ns)
        class Channel:
            async def receive_plist(self): return {"Processes":{42:[42,1]}}
        async def exercise():
            iterator=ns["__aiter__"](SimpleNamespace(channel=Channel()))
            self.assertEqual(await anext(iterator),"Processes")
            await iterator.aclose()
        asyncio.run(exercise())
