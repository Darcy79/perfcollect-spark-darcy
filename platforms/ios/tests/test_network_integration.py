import asyncio
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import threading
import time
import unittest
import test_combined_stream as combined_tests
import test_network_source as source_tests
from perfcollectios.network_source import NetworkSource
from perfcollectios.combined_stream import CombinedTransport
from perfcollectios.transport import TransportError

ROOT=Path(__file__).resolve().parents[1]

class NetworkReviewTests(unittest.TestCase):
    def test_external_cancellation_remains_primary_when_iterator_cleanup_fails(self):
        class Iterator:
            async def __anext__(self): await asyncio.Event().wait()
            async def aclose(self): raise RuntimeError("synthetic iterator close failure")
        class Service(source_tests.FakeNetwork):
            def __aiter__(self): return Iterator()
        async def exercise():
            source=source_tests.make_source(source_tests.FakeDvt(),Service([]),[],stop_timeout_s=.05)
            async with source:
                task=asyncio.create_task(source.run(lambda o:{"durable":True},threading.Event()))
                await asyncio.sleep(.02); task.cancel()
                with self.assertRaises(asyncio.CancelledError) as ctx: await task
                self.assertIn("network_cleanup",ctx.exception.network_cleanup_evidence)
        asyncio.run(exercise())
    def test_expired_acquisition_retains_independent_cleanup_grace(self):
        class SlowClose(source_tests.FakeNetwork):
            async def __aexit__(self,*args):
                await asyncio.sleep(.01)
                await super().__aexit__(*args)
        async def exercise():
            service=SlowClose([],hang=True)
            source=source_tests.make_source(source_tests.FakeDvt(),service,[],max_duration_s=.03,stop_timeout_s=.05)
            with self.assertRaises(TransportError) as ctx:
                async with source: await source.run(lambda o:{"durable":True},threading.Event())
            self.assertEqual(ctx.exception.code,"timeout")
            self.assertNotIn("network_cleanup",ctx.exception.evidence or {})
            self.assertEqual(service.exit_calls,1)
            self.assertTrue(all(r["status"]=="local_call_returned" for r in source.cleanup))
        asyncio.run(exercise())
    def test_integer_and_string_pid_aliases_are_complete_evidence_but_not_projected(self):
        async def exercise():
            evidence=[]; observations=[]
            service=source_tests.FakeNetwork([{42:source_tests.native_record(),"42":source_tests.native_record()},
                {42:source_tests.native_record(3,4)}])
            source=source_tests.make_source(source_tests.FakeDvt(),service,evidence)
            async with source: summary=await source.run(source_tests.durable_emit(observations),threading.Event())
            self.assertEqual(summary["identity_conflict_responses"],1)
            self.assertEqual(observations[0]["metrics"]["network.process_rx_bytes"]["value"],3)
            self.assertEqual(len(source_tests.dictionary_evidence(evidence[1])),2)
        asyncio.run(exercise())
    def test_shared_stop_also_interrupts_enter_without_losing_cleanup(self):
        async def exercise():
            stop=threading.Event()
            class Hanging(source_tests.FakeNetwork):
                async def __aenter__(self): await asyncio.Event().wait()
            service=Hanging([])
            source=source_tests.make_source(source_tests.FakeDvt(),service,[],stop_event=stop,stop_timeout_s=.05)
            asyncio.get_running_loop().call_later(.02,stop.set)
            started=time.monotonic()
            with self.assertRaises(asyncio.CancelledError): await source.__aenter__()
            self.assertLess(time.monotonic()-started,.5)
            self.assertEqual(service.exit_calls,1)
        asyncio.run(exercise())

class NetworkCombinedTests(unittest.TestCase):
    def test_actual_sdk_rpc_and_unsolicited_sources_share_one_reader(self):
        child=subprocess.run([sys.executable,"-B",str(ROOT/"tests/combined_dtx_worker.py"),"network"],capture_output=True,text=True,encoding="utf-8",timeout=30)
        self.assertEqual(child.returncode,0,child.stderr)
        result=json.loads(child.stdout)
        self.assertEqual(result["channels"],[4,5,6])
        self.assertEqual(result["received"]["network"],[10,20,30])
        self.assertEqual(result["network_rpc_requests"].count("startSamplingForPIDs:"),1)
        self.assertEqual(result["network_rpc_requests"].count("sampleAttributes:forPIDs:"),4)
        self.assertEqual(result["network_rpc_requests"].count("stopSamplingForPIDs:"),1)
        self.assertFalse(result["blocked_io_attempts"])
    def capture(self,mode="normal",**kwargs):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            return combined_tests.CombinedTests().capture(directory,mode,points=kwargs.pop("points",18),
                duration=kwargs.pop("duration",5),include_network=True,**kwargs)
    def test_three_sources_share_parent_ack_and_keep_warmup_full_other_pid_and_resets(self):
        result,events,records=self.capture()
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        counts=result["footer"]["details"]["combined"]["confirmed_by_source"]
        self.assertGreaterEqual(min(counts.values()),3)
        samples=[e["payload"]["samples"][0] for e in events if e["event"]=="sample_batch"]
        network=[s for s in samples if s["observation_source"]=="network"]
        self.assertTrue(all(s["target"]["process_id"]==1189 and len(s["metrics"])==2 for s in network))
        self.assertEqual([s["metrics"]["network.process_rx_bytes"]["value"] for s in network[:3]],[0,100,5])
        self.assertEqual(network[2]["metrics"]["network.process_rx_bytes"]["continuity"],"reset")
        self.assertTrue(all(m["unit"]=="bytes" and m["statistic"]=="cumulative_counter" for s in network for m in s["metrics"].values()))
        raws=[r["value"] for r in records if r["kind"]=="network_raw_event"]
        self.assertEqual(raws[0]["disposition"],"warming_up")
        self.assertEqual({k for k,v in raws[0]["raw_event"]["items"]},{1189,77})
        self.assertIn('"isoformat"',json.dumps(raws[0]))
        self.assertEqual(result["footer"]["details"]["synthetic_sdk_calls"].count("network_create"),1)
        for name in ("dvt_connect","tap_start","graphics_create","network_enter","network_exit","dvt_close"):
            self.assertEqual(result["footer"]["details"]["synthetic_sdk_calls"].count(name),1,name)
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],sum(counts.values()))
        self.assertLessEqual(result["footer"]["details"]["combined"]["output_queue_peak"],2)
    def test_default_0200_profile_is_unchanged_and_network_30s_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            old=CombinedTransport(directory)
            self.assertEqual((old.max_points,old.duration_s),(96,30))
            self.assertNotIn("network",old.independent_source_clocks)
            new=CombinedTransport(directory,include_network=True)
            self.assertEqual((new.max_points,new.duration_s),(72,15))
            self.assertEqual(new.describe()["capture_profile"],"sdk_sysmon_graphics_network_15s")
            with self.assertRaises(ValueError): CombinedTransport(directory,include_network=True,duration_s=30)
    def test_missing_and_conflicting_pid_fail_instead_of_faking_network_or_zero(self):
        for mode in ("network_missing","network_conflict"):
            result,_,records=self.capture(mode,points=60,duration=3)
            self.assertEqual(result["summary"]["status"],"failed",result["summary"])
            self.assertEqual(result["summary"]["code"],"source_semantics_unknown")
            self.assertEqual(result["footer"]["details"]["combined"]["confirmed_by_source"]["network"],0)
            self.assertGreater(sum(r["kind"]=="network_raw_event" for r in records),1)
    def test_network_source_close_rebind_and_time_regression_stop_all_sources(self):
        for mode,code in (("network_close","service_unavailable"),("network_rebind","target_disappeared"),("network_regress","source_time_regressed")):
            result,_,_=self.capture(mode,points=60)
            self.assertEqual(result["summary"]["code"],code,result["summary"])
            self.assertGreater(result["summary"]["sample_count"],0)
    def test_stop_cleanup_failure_and_first_error_are_preserved(self):
        result,_,_=self.capture(stop_after=12)
        self.assertEqual(result["summary"]["status"],"cancelled",result["summary"])
        self.assertEqual(result["summary"]["stream_terminal"]["worker_acknowledged_points"],12)
        result,_,_=self.capture("network_cleanup_fail")
        self.assertEqual(result["summary"]["code"],"cleanup_failed",result["summary"])
        result,_,_=self.capture("network_primary_cleanup_fail",points=60)
        self.assertEqual(result["summary"]["code"],"permission_denied",result["summary"])
        self.assertTrue(any(c["status"]=="failed" for c in result["summary"]["stream_terminal"]["cleanup"]))
    def test_slow_network_does_not_hold_other_sources_and_ack_timeout_is_global(self):
        result,_,_=self.capture("network_slow",points=30,duration=5)
        self.assertEqual(result["summary"]["status"],"complete",result["summary"])
        sources=[a["source"] for a in result["arrivals"]]
        first=sources.index("network")
        self.assertGreater(first,0)
        self.assertGreater(sources.count("graphics")+sources.count("sysmon"),sources.count("network"))
        result,_,_=self.capture(emit_delay=.7)
        self.assertEqual(result["summary"]["code"],"timeout",result["summary"])

if __name__=="__main__": unittest.main()
