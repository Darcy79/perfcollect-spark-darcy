import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
from perfcollectios.graphics_stream import GraphicsTransport,GRAPHICS_PROFILE
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.graphics_source import GraphicsSource
from perfcollectios.transport import TransportError
from test_graphics_source import FakeDvt,FakeGraphics,evidence_receiver

ROOT=Path(__file__).resolve().parents[1]

class GraphicsReviewTests(unittest.TestCase):
    def test_cancellation_resistant_callback_does_not_hold_source_deadline(self):
        async def exercise():
            release=asyncio.Event()
            async def stubborn(value):
                while not release.is_set():
                    try: await release.wait()
                    except asyncio.CancelledError: pass
                return {"durable":True}
            source=GraphicsSource(FakeDvt(),evidence_receiver([]),factory=lambda d:FakeGraphics([{"CoreAnimationFramesPerSecond":60}]),
                max_events=1,max_duration_s=.03,stop_timeout_s=.02)
            started=asyncio.get_running_loop().time()
            try:
                with self.assertRaises(TransportError) as ctx:
                    async with source: await source.run(stubborn,threading.Event())
                self.assertEqual(ctx.exception.code,"timeout")
                self.assertIn("graphics_cleanup",ctx.exception.evidence)
                self.assertLess(asyncio.get_running_loop().time()-started,.5)
            finally:
                release.set()
                await asyncio.sleep(.01)
        asyncio.run(exercise())

    def test_iterator_cleanup_failure_is_not_swallowed_on_success_or_emit_rejection(self):
        class Iterator:
            async def __anext__(self): return {"CoreAnimationFramesPerSecond":60}
            async def aclose(self): raise RuntimeError("iterator close failed")
        class Graphics(FakeGraphics):
            def __aiter__(self): return Iterator()
        for reject in (False,True):
            async def exercise():
                source=GraphicsSource(FakeDvt(),evidence_receiver([]),factory=lambda d:Graphics([]),max_events=1)
                async with source: await source.run(lambda o: False if reject else {"durable":True},threading.Event())
            with self.subTest(reject=reject),self.assertRaises(TransportError) as ctx: asyncio.run(exercise())
            self.assertEqual(ctx.exception.code,"emit_failed" if reject else "cleanup_failed")
            if reject: self.assertIn("graphics_cleanup",ctx.exception.evidence)

    def test_false_none_and_accepted_only_are_not_durable_receipts(self):
        for stage in ("sink","emit"):
            for receipt in (False,None,{"accepted":True}):
                async def exercise():
                    source=GraphicsSource(FakeDvt(),(lambda r:receipt) if stage=="sink" else evidence_receiver([]),
                        factory=lambda d:FakeGraphics([{"CoreAnimationFramesPerSecond":60}]),max_events=1)
                    async with source: await source.run((lambda o:receipt) if stage=="emit" else (lambda o:{"durable":True}),threading.Event())
                with self.subTest(stage=stage,receipt=receipt),self.assertRaises(TransportError) as ctx: asyncio.run(exercise())
                self.assertEqual(ctx.exception.code,"evidence_failed" if stage=="sink" else "emit_failed")

    def test_enter_sink_and_emit_awaitables_obey_total_deadline(self):
        for stage in ("enter","sink","emit"):
            async def hang(value=None): await asyncio.Event().wait()
            async def exercise():
                graphics=FakeGraphics([{"CoreAnimationFramesPerSecond":60}])
                if stage=="enter": graphics.__class__=type("HangingEnter",(FakeGraphics,),{"__aenter__":hang})
                source=GraphicsSource(FakeDvt(),hang if stage=="sink" else evidence_receiver([]),factory=lambda d:graphics,max_events=1,max_duration_s=.03)
                async with source: await source.run(hang if stage=="emit" else lambda o:{"durable":True},threading.Event())
            with self.subTest(stage=stage),self.assertRaises(TransportError) as ctx: asyncio.run(exercise())
            self.assertEqual(ctx.exception.code,"timeout")
            self.assertEqual(ctx.exception.evidence["stage"],{"sink":"evidence_sink"}.get(stage,stage))

class GraphicsControlledTests(unittest.TestCase):
    def capture(self,mode="normal",*,points=3,duration=2,stop_after=None):
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            transport=GraphicsTransport(directory,max_points=points,duration_s=duration,execution="synthetic",
                command=[sys.executable,"-B",str(ROOT/"tests/fake_graphics_stream_worker.py"),mode],
                preflight=lambda *a:{"ok":True,"execution":"synthetic"})
            events=[]; stop=threading.Event(); refs=[]
            def emit(event):
                events.append(event)
                if event["event"]=="sample_batch":
                    raw=json.loads(event["payload"]["raw_evidence"]["text"]); refs.extend(raw["native_evidence_ref"].values())
                    if stop_after and sum(e["event"]=="sample_batch" for e in events)>=stop_after: stop.set()
                return {"durable":True}
            try: summary=IOSAdapter(transport).collect(CaptureRequest("graphics-test","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=points),emit,stop)
            except CaptureFailure as exc: summary=exc.summary
            refs.append(summary["stream_terminal"]["evidence_ref"])
            manifest=verify_stream_archive(directory,"graphics-test",references=refs)
            rows=[json.loads(l) for l in next(Path(directory).glob("*.native.jsonl")).read_bytes().splitlines()]
            return summary,events,manifest,rows

    def test_same_owned_route_single_source_warmup_fps_and_gpu_diagnostics(self):
        summary,events,manifest,records=self.capture()
        self.assertEqual(summary["status"],"complete",summary)
        samples=[e["payload"]["samples"][0] for e in events if e["event"]=="sample_batch"]
        self.assertEqual([s["metrics"]["fps"]["value"] for s in samples],[None,0,60])
        self.assertTrue(all(set(s["metrics"])=={"fps"} and s["observation_mode"]=="metric_update" for s in samples))
        self.assertTrue(all(s["metrics"]["fps"]["scope"]=="display" and s["target"]["process_id"] is None for s in samples))
        footer=records[-1]["value"]; calls=footer["details"]["synthetic_sdk_calls"]
        for name in ("graphics_create","graphics_enter","graphics_exit","dvt_connect","dvt_close","owned_rsd_open","owned_rsd_close"):
            self.assertEqual(calls.count(name),1)
        self.assertNotIn("tap_start",calls)
        self.assertNotIn("info_connect",calls)
        self.assertEqual(footer["details"]["graphics"]["valid_fps_observations"],2)
        self.assertEqual(manifest["references_checked"],7)
        self.assertEqual(sum(r["kind"]=="graphics_raw_event" for r in records),3)

    def test_stop_after_warmup_and_source_close_keep_confirmed_points(self):
        summary,_,manifest,_=self.capture(stop_after=1)
        self.assertEqual(summary["status"],"cancelled",summary)
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],1)
        summary,_,_,_=self.capture("close",points=4)
        self.assertEqual(summary["status"],"failed")
        self.assertEqual(summary["code"],"service_unavailable")
        self.assertEqual(summary["sample_count"],2)

    def test_duration_is_controlled_and_stop_failure_is_not_complete(self):
        summary,_,_,_=self.capture("hang",points=4,duration=1)
        self.assertEqual(summary["status"],"complete",summary)
        self.assertEqual(summary["termination_trigger"],"duration_limit")
        summary,_,_,_=self.capture("exit_error")
        self.assertEqual(summary["status"],"failed",summary)
        self.assertEqual(summary["code"],"cleanup_failed")

    def test_single_dictionary_dispatch_wrapper_is_decoded_but_raw_preserved(self):
        summary,events,_,records=self.capture("dispatch")
        self.assertEqual(summary["sample_count"],3,summary)
        raw=next(r["value"]["raw_event"] for r in records if r["kind"]=="graphics_raw_event")
        self.assertEqual(raw["$type"],"tuple")

    def test_host_clock_regression_fails_without_retiming_confirmed_point(self):
        summary,events,_,_=self.capture("host_regress")
        self.assertEqual(summary["status"],"failed",summary)
        self.assertEqual(summary["code"],"source_time_regressed")
        self.assertEqual(summary["sample_count"],1)
        self.assertEqual(summary["stream_terminal"]["worker_acknowledged_points"],1)
