import asyncio
import json
from pathlib import Path
import tempfile
import unittest
import test_combined_stream as combined_tests
from perfcollectios.combined_stream import CombinedTransport
from perfcollectios.stream_evidence import EvidenceSpool
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.transport import TransportError

ROOT=Path(__file__).resolve().parents[1]

class Network30Tests(unittest.TestCase):
    def capture(self,mode="normal",**kwargs):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            result=combined_tests.CombinedTests().capture(directory,mode,include_network=True,network_window_s=30,
                points=kwargs.pop("points",18),duration=kwargs.pop("duration",5),**kwargs)
            data=result[0]; ack=data["summary"]["stream_terminal"]["worker_acknowledged_points"]
            self.assertEqual([item["point_seq"] for item in data["arrivals"][:ack]],list(range(ack)))
            self.assertEqual(sum(data["footer"]["details"]["combined"]["confirmed_by_source"].values()),ack)
            self.assertGreaterEqual(data["archive"]["references_checked"],2*ack+1)
            return result
    def test_stop_between_raw_persistence_and_enqueue_is_cooperative_not_emit_failure(self):
        import threading
        from types import SimpleNamespace
        import test_network_source as fixtures
        from fake_dvt_sdk import FakeRsdSDK
        from perfcollectios.network_combined import NetworkCombinedSession
        from perfcollectios.network_source import NetworkSource
        async def exercise(directory):
            spool=EvidenceSpool(directory,"cooperative-stop")
            session=NetworkCombinedSession({"capture_source":"combined_network_30s","max_points":18},FakeRsdSDK(),spool,
                SimpleNamespace(stop=threading.Event()),lambda value:None,stop_exception=RuntimeError)
            def evidence(record):
                if record["disposition"]=="observed": session.closing=True
                return {"durable":True,"reference":{"record_seq":record["event_seq"]}}
            service=fixtures.FakeNetwork([{42:fixtures.native_record(1,2)}])
            source=NetworkSource(fixtures.FakeDvt(),42,fixtures.TARGET,evidence,factory=lambda *args:service,max_observations=1,max_events=4,stop_event=session)
            async def emit(observation): return await session._submit("network",{},observation["raw_evidence_ref"])
            try:
                async with source: summary=await source.run(emit,session)
                self.assertEqual(summary["status"],"cancelled")
                self.assertEqual(summary["observations"],0)
            finally: spool.close()
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory: asyncio.run(exercise(directory))
    def test_explicit_profile_defaults_and_old_windows_keep_their_meaning(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            old=CombinedTransport(directory,include_network=True)
            self.assertEqual((old.max_points,old.duration_s),(72,15))
            with self.assertRaises(ValueError): CombinedTransport(directory,include_network=True,duration_s=30)
            new=CombinedTransport(directory,include_network=True,network_window_s=30)
            self.assertEqual((new.max_points,new.duration_s),(112,30))
            descriptor=new.describe()
            self.assertEqual(descriptor["capture_profile"],"sdk_sysmon_graphics_network_30s")
            self.assertEqual(descriptor["minimum_receiver_event_budget"],116)
            self.assertEqual(sum(descriptor["source_evidence_limits"].values()),56*1024*1024)
            with self.assertRaises(ValueError): CombinedTransport(directory,include_network=True,network_window_s=30,max_points=113)
            with self.assertRaises(ValueError): CombinedTransport(directory,network_window_s=30)
            self.assertFalse(new.include_gpu)
    def test_known_instance_counter_reset_is_explicit_and_never_becomes_a_rate(self):
        result,events,_=self.capture()
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        details=result["footer"]["details"]["combined"]
        self.assertEqual(details["profile"],"sdk_sysmon_graphics_network_30s")
        self.assertEqual(details["network_counter_reset_count"],2)
        self.assertEqual(len(details["network_counter_reset_notes"]),2)
        self.assertGreaterEqual(min(details["confirmed_by_source"].values()),3)
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],18)
    def test_unknown_instance_does_not_start_network_or_bind_from_fps(self):
        result,_,_=self.capture("network30_unknown_instance")
        self.assertEqual(result["summary"]["code"],"source_semantics_unknown",result["summary"])
        self.assertNotIn("network_create",result["footer"]["details"]["synthetic_sdk_calls"])
        self.assertGreater(result["summary"]["sample_count"],0)
    def test_stop_slow_receiver_and_partial_source_failure_retain_confirmed_evidence(self):
        result,_,_=self.capture(stop_after=12)
        self.assertEqual(result["summary"]["status"],"cancelled",result["summary"])
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],12)
        result,_,_=self.capture("network_close",points=60)
        self.assertEqual(result["summary"]["code"],"service_unavailable",result["summary"])
        self.assertGreater(result["summary"]["sample_count"],0)
        result,_,_=self.capture(emit_delay=.7)
        self.assertEqual(result["summary"]["code"],"timeout",result["summary"])
    def test_first_point_failure_byte_exhaustion_and_cleanup_timeout_are_bounded(self):
        result,_,_=self.capture("network30_before_first")
        self.assertEqual(result["summary"]["status"],"failed")
        self.assertEqual(result["summary"]["sample_count"],0)
        result,_,_=self.capture("network30_bytes",points=60)
        self.assertEqual(result["summary"]["code"],"budget_exceeded",result["summary"])
        self.assertGreater(result["summary"]["sample_count"],0)
        self.assertLessEqual(result["footer"]["details"]["combined"]["source_evidence_bytes"]["network_raw"],5000)
        result,_,_=self.capture("network30_cleanup_hang")
        self.assertEqual(result["summary"]["code"],"cleanup_failed",result["summary"])
        self.assertLess(result["elapsed_s"],10)
    def test_forced_reap_keeps_original_error_and_durable_footer(self):
        result,_,_=self.capture("network30_uncancellable_cleanup",points=60)
        summary=result["summary"]
        self.assertEqual(summary["code"],"permission_denied",summary)
        self.assertEqual(summary["stream_terminal"]["code"],"permission_denied")
        self.assertNotEqual(summary["stream_terminal"]["worker_returncode"],0)
        self.assertEqual(summary["stream_terminal"]["worker_exit_error"]["code"],"cleanup_failed")
        self.assertTrue(result["archive"]["complete"])
        self.assertLess(result["elapsed_s"],20)
    def test_reference_boundary_reserves_warmup_diagnostics_and_terminal(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            spool=EvidenceSpool(directory,"reference-budget")
            spool.append("start",{"session_id":"reference-budget"})
            extra=[spool.append("network_raw_event",{"disposition":"warming_up"})]
            points=[]
            for seq in range(112):
                packet=spool.append("network_raw_event",{"synthetic_fixture":seq})
                projection=spool.append("point_projection",{"projection":{"point_seq":seq},"packet_ref":packet})
                points.extend((packet,projection))
            for seq in range(30): extra.append(spool.append("diagnostic_fixture",{"seq":seq}))
            terminal=spool.append("terminal",{"terminal":{"session_id":"reference-budget","status":"failed"}},footer=True)
            spool.close()
            refs=points+extra+[terminal]
            self.assertEqual(len(refs),256)
            self.assertEqual(verify_stream_archive(directory,"reference-budget",references=refs)["references_checked"],256)
            with self.assertRaises(TransportError) as ctx: verify_stream_archive(directory,"reference-budget",references=refs+[terminal])
            self.assertEqual(ctx.exception.code,"budget_exceeded")

if __name__=="__main__": unittest.main()
