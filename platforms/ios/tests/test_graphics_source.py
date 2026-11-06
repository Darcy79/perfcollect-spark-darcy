import asyncio
from pathlib import Path
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.graphics_source import GraphicsSource
from perfcollectios.transport import TransportError


class FakeDvt:
    def __init__(self):
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


class FakeGraphics:
    def __init__(self, events, *, hang=False, exit_error=None, hang_exit=False,
                 read_error=None, on_waiting=None):
        self.events = events
        self.hang = hang
        self.exit_error = exit_error
        self.hang_exit = hang_exit
        self.read_error = read_error
        self.on_waiting = on_waiting
        self.enter_calls = 0
        self.exit_calls = 0
        self.fps_calls = 0
        self.exhausted = False
        self.waiting = False

    async def __aenter__(self):
        self.enter_calls += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exit_calls += 1
        if self.hang_exit:
            await asyncio.Event().wait()
        if self.exit_error is not None:
            raise self.exit_error

    async def __aiter__(self):
        for event in self.events:
            yield event
        self.exhausted = True
        if self.read_error is not None:
            raise self.read_error
        if self.hang:
            self.waiting = True
            if self.on_waiting is not None:
                self.on_waiting()
            await asyncio.Event().wait()

    async def fps(self):
        self.fps_calls += 1
        if False:
            yield 0


def evidence_receiver(records):
    def receive(record):
        records.append(record)
        return {"durable": True, "reference": {"record_seq": record["event_seq"]}}
    return receive


def dictionary_evidence(record):
    encoded = record["raw_event"]
    if not isinstance(encoded, dict) or encoded.get("$type") != "dict":
        raise AssertionError("not an encoded dictionary")
    return {key: value for key, value in encoded["items"]}


class GraphicsSourceTests(unittest.TestCase):
    def test_single_stream_warmup_zero_gpu_fields_and_incremental_delivery(self):
        dvt = FakeDvt()
        events = [
            {"CoreAnimationFramesPerSecond": 7, "Device Utilization %": 1},
            {"CoreAnimationFramesPerSecond": 0, "Device Utilization %": 0,
             "Renderer Utilization %": 12.5, "Tiler Utilization %": None, "timestamp": 123},
            {"CoreAnimationFramesPerSecond": 60},
            {"CoreAnimationFramesPerSecond": 59.5},
        ]
        graphics = FakeGraphics(events)
        factory_calls = []
        clock_values = iter(range(1_000_000_000, 10_000_000_000, 1_000_000_000))

        def factory(parent):
            factory_calls.append(parent)
            return graphics

        async def exercise():
            evidence, observations = [], []
            source = GraphicsSource(dvt, evidence_receiver(evidence), factory=factory,
                                    provenance="synthetic", source_version="synthetic-graphics-v1",
                                    clock=lambda: next(clock_values), max_events=4)
            def emit(observation):
                if len(observations) == 1:
                    self.assertFalse(graphics.exhausted)
                observations.append(observation)
                return {"durable": True}
            async with source:
                summary = await source.run(emit, threading.Event())
            return source, summary, evidence, observations

        source, summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["termination_trigger"], "event_limit")
        self.assertEqual(summary["raw_events"], 4)
        self.assertEqual(summary["observations"], 4)
        self.assertEqual(summary["warmup_events"], 1)
        self.assertEqual(summary["cleanup"], [{"action": "graphics_exit", "status": "local_call_returned"}])
        self.assertEqual(factory_calls, [dvt])
        self.assertEqual((graphics.enter_calls, graphics.exit_calls, graphics.fps_calls), (1, 1, 0))
        self.assertEqual(dvt.close_calls, 0)
        self.assertEqual([item["event_seq"] for item in observations], list(range(4)))
        self.assertEqual([item["raw_evidence_ref"] for item in observations],
                         [{"record_seq": index} for index in range(4)])
        self.assertEqual([item["host_observed_monotonic_ns"] for item in observations],
                         [1_000_000_000, 2_000_000_000, 3_000_000_000, 4_000_000_000])
        self.assertEqual([item["metrics"]["fps"]["value"] for item in observations], [None, 0, 60, 59.5])
        self.assertEqual(observations[0]["metrics"]["fps"]["availability"], "temporarily_unavailable")
        self.assertEqual(evidence[0]["disposition"], "warming_up")
        self.assertTrue(all(item["metrics"]["fps"]["scope"] == "display" for item in observations))
        self.assertTrue(all(item["metrics"]["fps"]["window"]["value"] is None for item in observations))
        gpu = observations[1]["metrics"]
        self.assertEqual(gpu["gpu.device_utilization"]["value"], 0)
        self.assertEqual(gpu["gpu.renderer_utilization"]["value"], 12.5)
        self.assertEqual(gpu["gpu.device_utilization"]["unit"], "unknown")
        self.assertEqual(gpu["gpu.device_utilization"]["availability"], "unknown")
        self.assertEqual(gpu["gpu.device_utilization"]["semantic_status"], "candidate_unverified")
        self.assertIsNone(gpu["gpu.tiler_utilization"]["value"])
        self.assertEqual(gpu["gpu.tiler_utilization"]["availability"], "temporarily_unavailable")
        self.assertEqual(observations[2]["metrics"]["gpu.renderer_utilization"]["availability"], "unsupported")
        self.assertEqual(observations[1]["native_time"]["fields"]["timestamp"],
                         {"value": 123, "native_python_type": "builtins.int",
                          "unit": "unknown", "clock_domain": "unknown"})
        self.assertEqual(dictionary_evidence(evidence[1])["CoreAnimationFramesPerSecond"], 0)

    def test_null_invalid_and_missing_values_never_become_zero_and_raw_is_retained(self):
        events = [{"CoreAnimationFramesPerSecond": 1}]
        values = [None, True, -1, float("nan"), "60"]
        events.extend({"CoreAnimationFramesPerSecond": value} for value in values)
        events.append({})
        graphics = FakeGraphics(events)

        async def exercise():
            evidence, observations = [], []
            source = GraphicsSource(FakeDvt(), evidence_receiver(evidence), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture", max_events=len(events))
            async with source:
                await source.run(lambda observation: observations.append(observation) or {"durable": True}, threading.Event())
            return evidence, observations

        evidence, observations = asyncio.run(exercise())
        self.assertEqual(len(evidence), len(events))
        self.assertEqual([item["metrics"]["fps"]["value"] for item in observations[1:]], [None] * 6)
        self.assertEqual([item["metrics"]["fps"]["availability"] for item in observations[1:]],
                         ["temporarily_unavailable", "unknown", "unknown", "unknown", "unknown", "unsupported"])
        self.assertEqual(observations[2]["metrics"]["fps"]["native_value"], True)
        self.assertEqual(observations[4]["metrics"]["fps"]["native_value"],
                         {"$type": "nonfinite_float", "value": "nan"})
        self.assertEqual(dictionary_evidence(evidence[4])["CoreAnimationFramesPerSecond"],
                         {"$type": "nonfinite_float", "value": "nan"})
        self.assertTrue(all(item["metrics"]["gpu.device_utilization"]["value"] is None for item in observations))

    def test_non_dictionary_notifications_are_recorded_without_consuming_warmup(self):
        graphics = FakeGraphics(["notice", None, ["notice"], {"CoreAnimationFramesPerSecond": 9},
                                 {"CoreAnimationFramesPerSecond": 0}])

        async def exercise():
            evidence, observations = [], []
            source = GraphicsSource(FakeDvt(), evidence_receiver(evidence), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture", max_events=5)
            async with source:
                summary = await source.run(lambda observation: observations.append(observation) or {"durable": True}, threading.Event())
            return summary, evidence, observations

        summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary["ignored_non_mapping_events"], 3)
        self.assertEqual([item["disposition"] for item in evidence],
                         ["ignored_non_mapping"] * 3 + ["warming_up", "observed"])
        self.assertEqual([item["metrics"]["fps"]["availability"] for item in observations],
                         ["temporarily_unavailable", "supported"])
        self.assertEqual(observations[1]["metrics"]["fps"]["value"], 0)
        self.assertEqual(evidence[1]["raw_event"], None)

    def test_stop_cancels_pending_subscription_and_preserves_delivered_observation(self):
        stop = threading.Event()
        graphics = FakeGraphics([{"CoreAnimationFramesPerSecond": 8}], hang=True,
                                on_waiting=lambda: (setattr(graphics, "waiting", True), stop.set()))

        async def exercise():
            evidence, observations = [], []
            source = GraphicsSource(FakeDvt(), evidence_receiver(evidence), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture", max_events=4)
            async with source:
                summary = await source.run(lambda observation: observations.append(observation) or {"durable": True}, stop)
            return source, summary, evidence, observations

        source, summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(summary["termination_trigger"], "stop_requested")
        self.assertEqual(len(observations), 1)
        self.assertEqual(len(evidence), 1)
        self.assertTrue(graphics.waiting)
        self.assertEqual(graphics.exit_calls, 1)
        self.assertEqual(source.last_summary["cleanup"][0]["status"], "local_call_returned")

    def test_source_close_and_read_error_have_distinct_primary_failures(self):
        async def closed():
            graphics = FakeGraphics([{"CoreAnimationFramesPerSecond": 1}])
            source = GraphicsSource(FakeDvt(), evidence_receiver([]), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture", max_events=2)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())
            return graphics

        with self.assertRaises(TransportError) as ctx:
            asyncio.run(closed())
        self.assertEqual(ctx.exception.code, "service_unavailable")
        self.assertEqual(ctx.exception.evidence["termination_category"], "source_closed")

        async def read_failure():
            graphics = FakeGraphics([], read_error=RuntimeError("synthetic read failed"),
                                    exit_error=RuntimeError("synthetic stop failed"))
            source = GraphicsSource(FakeDvt(), evidence_receiver([]), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture", max_events=1)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaisesRegex(RuntimeError, "synthetic read failed") as read_ctx:
            asyncio.run(read_failure())
        cleanup = read_ctx.exception.graphics_cleanup_evidence["graphics_cleanup"]
        self.assertTrue(cleanup["remote_cleanup"] == "unknown")
        self.assertEqual(cleanup["cleanup"][0]["error_type"], "RuntimeError")

    def test_cleanup_failure_is_visible_after_completion_and_cancellation(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                stop = threading.Event()
                graphics = FakeGraphics([{"CoreAnimationFramesPerSecond": 3}], hang=cancelled,
                                        on_waiting=stop.set, exit_error=RuntimeError("stop failed"))

                async def exercise():
                    source = GraphicsSource(FakeDvt(), evidence_receiver([]), factory=lambda dvt: graphics,
                                            provenance="synthetic", source_version="fixture",
                                            max_events=2 if cancelled else 1)
                    async with source:
                        await source.run(lambda observation: {"durable": True}, stop)
                    return source

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(exercise())
                self.assertEqual(ctx.exception.code, "cleanup_failed")
                self.assertEqual(graphics.exit_calls, 1)

    def test_graphics_exit_has_a_deadline(self):
        graphics = FakeGraphics([{"CoreAnimationFramesPerSecond": 3}], hang_exit=True)

        async def exercise():
            source = GraphicsSource(FakeDvt(), evidence_receiver([]), factory=lambda dvt: graphics,
                                    provenance="synthetic", source_version="fixture",
                                    max_events=1, stop_timeout_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as ctx:
            asyncio.run(exercise())
        self.assertEqual(ctx.exception.code, "cleanup_failed")
        self.assertEqual(ctx.exception.evidence["cleanup"][0]["error_type"], "TimeoutError")

    def test_evidence_failure_and_byte_budget_stop_before_projection(self):
        for mode in ("sink_error", "byte_budget"):
            with self.subTest(mode=mode):
                graphics = FakeGraphics([{"CoreAnimationFramesPerSecond": 3}])
                observations = []

                def failing_sink(record):
                    raise ValueError("disk failed")

                async def exercise():
                    sink = failing_sink if mode == "sink_error" else evidence_receiver([])
                    source = GraphicsSource(FakeDvt(), sink, factory=lambda dvt: graphics,
                                            provenance="synthetic", source_version="fixture", max_events=1,
                                            max_evidence_bytes=64 * 1024 if mode == "sink_error" else 100)
                    async with source:
                        await source.run(lambda observation: observations.append(observation) or {"durable": True}, threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(exercise())
                self.assertEqual(ctx.exception.code, "evidence_failed" if mode == "sink_error" else "budget_exceeded")
                self.assertEqual(observations, [])
                self.assertEqual(graphics.exit_calls, 1)

    def test_total_duration_and_no_automatic_retry(self):
        graphics = FakeGraphics([], hang=True)
        factory_calls = []

        def factory(dvt):
            factory_calls.append(dvt)
            return graphics

        async def exercise():
            source = GraphicsSource(FakeDvt(), evidence_receiver([]), factory=factory,
                                    provenance="synthetic", source_version="fixture",
                                    max_events=1, max_duration_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as ctx:
            asyncio.run(exercise())
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertEqual(ctx.exception.evidence["termination_category"], "duration_limit")
        self.assertEqual(len(factory_calls), 1)
        self.assertEqual(graphics.exit_calls, 1)


if __name__ == "__main__":
    unittest.main()
