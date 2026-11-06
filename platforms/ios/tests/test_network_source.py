import asyncio
import datetime
import inspect
from pathlib import Path
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.network_source import NetworkSource, _default_factory
from perfcollectios.transport import TransportError

PID = 42
TARGET = {"bundle_id": "com.example.offline", "device_id": "synthetic-device"}


def native_record(rx=0, tx=0, *, pid=PID, **extra):
    return {"pid": pid, "net.rx.bytes": rx, "net.tx.bytes": tx, **extra}


def dictionary_evidence(record):
    encoded = record["raw_event"]
    if not isinstance(encoded, dict) or encoded.get("$type") != "dict":
        raise AssertionError("not an encoded dictionary")
    return {key: value for key, value in encoded["items"]}


def evidence_receiver(records):
    def receive(record):
        records.append(record)
        return {"durable": True, "reference": {"record_seq": record["event_seq"]}}
    return receive


def durable_emit(observations):
    def emit(observation):
        observations.append(observation)
        return {"durable": True}
    return emit


class FakeDvt:
    def __init__(self):
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


class FakeNetwork:
    def __init__(self, events, *, warmup=None, hang=False,
                 enter_error=None, exit_error=None, read_error=None,
                 hang_exit=False, on_waiting=None):
        self.events = events
        self.warmup_sample = warmup
        self.hang = hang
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.read_error = read_error
        self.hang_exit = hang_exit
        self.on_waiting = on_waiting
        self.enter_calls = 0
        self.exit_calls = 0
        self.exhausted = False

    async def __aenter__(self):
        self.enter_calls += 1
        if self.enter_error is not None:
            raise self.enter_error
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
            if self.on_waiting is not None:
                self.on_waiting()
            await asyncio.Event().wait()


def make_source(dvt, service, evidence, **overrides):
    options = {
        "factory": lambda parent, pids, interval: service,
        "provenance": "synthetic",
        "source_version": "synthetic-network-v1",
        "max_observations": 1,
        "max_events": 8,
    }
    options.update(overrides)
    return NetworkSource(dvt, PID, TARGET, evidence_receiver(evidence), **options)


class NetworkSourceTests(unittest.TestCase):
    def test_warmup_three_incremental_observations_full_pid_evidence_and_native_time(self):
        dvt = FakeDvt()
        timestamp = datetime.datetime(2026, 10, 27, 1, 2, 3,
                                      tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        events = [
            {PID: native_record(0, 0, **{"net.bytes": 0, "net.packets": 0}), 99: native_record(8, 9, pid=99)},
            {PID: native_record(10, 20, **{"net.rx.bytes.delta": 10, "net.tx.bytes.delta": 20,
                                            "net.bytes": 30, "net.packets": 3, "time": timestamp})},
            {PID: native_record(15, 25)},
        ]
        service = FakeNetwork(events, warmup={PID: native_record(900, 800)})
        factory_calls = []
        clock_values = iter(range(1_000_000_000, 5_000_000_000, 1_000_000_000))

        def factory(parent, pids, interval):
            factory_calls.append((parent, pids, interval))
            return service

        async def exercise():
            evidence, observations = [], []
            source = NetworkSource(dvt, PID, TARGET, evidence_receiver(evidence), factory=factory,
                                   provenance="synthetic", source_version="fixture",
                                   clock=lambda: next(clock_values), max_observations=3, max_events=8)

            def emit(observation):
                if len(observations) == 1:
                    self.assertFalse(service.exhausted)
                observations.append(observation)
                return {"durable": True}

            async with source:
                summary = await source.run(emit, threading.Event())
            return source, summary, evidence, observations

        source, summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["termination_trigger"], "observation_limit")
        self.assertEqual((summary["raw_events"], summary["observations"], summary["warmup_events"]), (4, 3, 1))
        self.assertEqual(factory_calls, [(dvt, [PID], 1000)])
        self.assertEqual((service.enter_calls, service.exit_calls), (1, 1))
        self.assertEqual(dvt.close_calls, 0)
        self.assertEqual([item["disposition"] for item in evidence], ["warming_up"] + ["observed"] * 3)
        self.assertEqual(set(dictionary_evidence(evidence[1])), {PID, 99})
        self.assertEqual([item["metrics"]["network.process_rx_bytes"]["value"] for item in observations],
                         [0, 10, 15])
        self.assertEqual([item["metrics"]["network.process_tx_bytes"]["value"] for item in observations],
                         [0, 20, 25])
        self.assertEqual([item["host_observed_monotonic_ns"] for item in observations],
                         [2_000_000_000, 3_000_000_000, 4_000_000_000])
        self.assertTrue(all(item["raw_evidence_ref"] == {"record_seq": index + 1}
                            for index, item in enumerate(observations)))
        metric = observations[1]["metrics"]["network.process_rx_bytes"]
        self.assertEqual((metric["key"], metric["unit"], metric["scope"], metric["statistic"]),
                         ("network.process_rx_bytes", "bytes", "process", "cumulative_counter"))
        self.assertEqual(metric["window"]["value"], None)
        self.assertNotIn("network.process_rx_bytes_per_second", observations[1]["metrics"])
        self.assertEqual(observations[1]["source_deltas"]["net.rx.bytes.delta"]["native_value"], 10)
        native_time = observations[1]["native_time"]["fields"]["time"]
        self.assertEqual(native_time["value"]["utc_isoformat"], "2026-10-26T17:02:03+00:00")
        self.assertEqual(native_time["native_python_type"], "datetime.datetime")
        self.assertFalse(observations[1]["native_time"]["host_clock_aligned"])

    def test_empty_other_pid_and_identity_conflicts_are_evidence_not_observations(self):
        events = [None, {}, {99: native_record(pid=99)}, {str(PID): native_record()},
                  {PID: {"pid": 99}}, {PID: {"pid": str(PID)}}, {PID: native_record(7, 8)}]
        service = FakeNetwork(events, warmup={})

        async def exercise():
            evidence, observations = [], []
            source = make_source(FakeDvt(), service, evidence)
            async with source:
                summary = await source.run(durable_emit(observations), threading.Event())
            return summary, evidence, observations

        summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary["observations"], 1)
        self.assertEqual(summary["ignored_responses"], 2)
        self.assertEqual(summary["target_missing_responses"], 2)
        self.assertEqual(summary["identity_conflict_responses"], 2)
        self.assertEqual([item["disposition"] for item in evidence[1:-1]],
                         ["empty_response", "empty_response", "target_missing", "target_missing",
                          "identity_conflict", "identity_conflict"])
        self.assertEqual(observations[0]["metrics"]["network.process_rx_bytes"]["value"], 7)
        self.assertIn(99, dictionary_evidence(evidence[3]))

    def test_zero_missing_null_invalid_counters_and_counter_reset(self):
        events = [
            {PID: native_record(0, 0)},
            {PID: {"pid": PID}},
            {PID: native_record(None, True)},
            {PID: native_record(-1, 1.5)},
            {PID: native_record(float("nan"), "2")},
            {PID: native_record(10, 10)},
            {PID: native_record(5, 11)},
            {PID: native_record(6, 12)},
        ]
        service = FakeNetwork(events, warmup=None)

        async def exercise():
            evidence, observations = [], []
            source = make_source(FakeDvt(), service, evidence, max_observations=len(events), max_events=12)
            async with source:
                await source.run(durable_emit(observations), threading.Event())
            return source, observations

        source, observations = asyncio.run(exercise())
        rx = [item["metrics"]["network.process_rx_bytes"] for item in observations]
        self.assertEqual([item["value"] for item in rx], [0, None, None, None, None, 10, 5, 6])
        self.assertEqual([item["availability"] for item in rx[:5]],
                         ["supported", "unsupported", "temporarily_unavailable", "unknown", "unknown"])
        self.assertEqual(rx[4]["native_value"], {"$type": "nonfinite_float", "value": "nan"})
        self.assertEqual([item["continuity"] for item in rx[5:]], ["continuous", "reset", "continuous"])
        self.assertEqual(rx[6]["previous_value"], 10)
        self.assertEqual(source.last_summary["counter_resets"], 1)

    def test_only_durable_evidence_and_emit_ack_count_as_delivered(self):
        for ack in (None, False, {"accepted": True}, {"durable": False}):
            with self.subTest(emit_ack=ack):
                service = FakeNetwork([{PID: native_record()}], warmup={})

                async def bad_emit():
                    source = make_source(FakeDvt(), service, [])
                    async with source:
                        await source.run(lambda observation: ack, threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(bad_emit())
                self.assertEqual(ctx.exception.code, "emit_failed")
                self.assertEqual(service.exit_calls, 1)

        for ack in (None, {"accepted": True}, {"durable": True, "reference": {}}):
            with self.subTest(evidence_ack=ack):
                service = FakeNetwork([], warmup={})

                async def bad_evidence():
                    source = NetworkSource(FakeDvt(), PID, TARGET, lambda record: ack,
                                           factory=lambda parent, pids, interval: service,
                                           provenance="synthetic", source_version="fixture")
                    async with source:
                        await source.run(lambda observation: {"durable": True}, threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(bad_evidence())
                self.assertEqual(ctx.exception.code, "evidence_failed")

    def test_evidence_failure_and_unsupported_native_value_block_projection(self):
        for mode in ("sink_error", "unsupported"):
            with self.subTest(mode=mode):
                service = FakeNetwork([{PID: native_record()}], warmup={})
                observations = []

                def failing_sink(record):
                    raise OSError("synthetic disk failure")

                async def exercise():
                    dvt = FakeDvt()
                    if mode == "sink_error":
                        source = NetworkSource(dvt, PID, TARGET, failing_sink,
                                               factory=lambda parent, pids, interval: service,
                                               provenance="synthetic", source_version="fixture")
                    else:
                        service.warmup_sample = {"unsupported": object()}
                        source = make_source(dvt, service, [])
                    async with source:
                        await source.run(durable_emit(observations), threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(exercise())
                self.assertEqual(ctx.exception.code, "evidence_failed" if mode == "sink_error" else "protocol_error")
                self.assertEqual(observations, [])

    def test_stop_while_waiting_preserves_only_durable_points(self):
        stop = threading.Event()
        service = FakeNetwork([{PID: native_record(1, 2)}], warmup={}, hang=True, on_waiting=stop.set)

        async def exercise():
            evidence, observations = [], []
            source = make_source(FakeDvt(), service, evidence, max_observations=3)
            async with source:
                summary = await source.run(durable_emit(observations), stop)
            return source, summary, evidence, observations

        source, summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual((summary["status"], summary["termination_trigger"]), ("cancelled", "stop_requested"))
        self.assertEqual((summary["observations"], len(evidence), len(observations)), (1, 2, 1))
        self.assertEqual(service.exit_calls, 1)

    def test_source_close_and_permission_failure_remain_distinct(self):
        async def closed():
            service = FakeNetwork([], warmup={})
            source = make_source(FakeDvt(), service, [], max_observations=2)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as closed_ctx:
            asyncio.run(closed())
        self.assertEqual(closed_ctx.exception.code, "service_unavailable")

        async def denied():
            service = FakeNetwork([], warmup={}, read_error=PermissionError("synthetic denied"))
            source = make_source(FakeDvt(), service, [])
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaisesRegex(PermissionError, "synthetic denied"):
            asyncio.run(denied())

    def test_enter_failure_normal_cleanup_failure_and_primary_plus_cleanup_failure(self):
        async def enter_failure():
            service = FakeNetwork([], enter_error=PermissionError("enter denied"),
                                  exit_error=RuntimeError("stop failed"))
            source = make_source(FakeDvt(), service, [])
            async with source:
                pass

        with self.assertRaisesRegex(PermissionError, "enter denied") as enter_ctx:
            asyncio.run(enter_failure())
        self.assertIn("network_cleanup", enter_ctx.exception.network_cleanup_evidence)

        async def exit_failure():
            service = FakeNetwork([{PID: native_record()}], warmup={}, exit_error=RuntimeError("stop failed"))
            source = make_source(FakeDvt(), service, [])
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as exit_ctx:
            asyncio.run(exit_failure())
        self.assertEqual(exit_ctx.exception.code, "cleanup_failed")

        async def read_and_exit_failure():
            service = FakeNetwork([], warmup={}, read_error=RuntimeError("read failed"),
                                  exit_error=RuntimeError("stop failed"))
            source = make_source(FakeDvt(), service, [])
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaisesRegex(RuntimeError, "read failed") as primary_ctx:
            asyncio.run(read_and_exit_failure())
        self.assertIn("network_cleanup", primary_ctx.exception.network_cleanup_evidence)

    def test_read_slow_consumer_and_cancellation_ignoring_callback_are_bounded(self):
        async def read_timeout():
            service = FakeNetwork([], warmup={}, hang=True)
            source = make_source(FakeDvt(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as read_ctx:
            asyncio.run(read_timeout())
        self.assertEqual(read_ctx.exception.code, "timeout")

        async def slow_emit():
            service = FakeNetwork([{PID: native_record()}], warmup={})
            source = make_source(FakeDvt(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)

            async def emit(observation):
                await asyncio.sleep(1)
                return {"durable": True}

            async with source:
                await source.run(emit, threading.Event())

        with self.assertRaises(TransportError) as slow_ctx:
            asyncio.run(slow_emit())
        self.assertEqual(slow_ctx.exception.code, "timeout")

        async def ignoring_cancel():
            service = FakeNetwork([{PID: native_record()}], warmup={})
            source = make_source(FakeDvt(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)

            async def emit(observation):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.Event().wait()

            async with source:
                await source.run(emit, threading.Event())

        started = time.monotonic()
        with self.assertRaises(TransportError) as ignoring_ctx:
            asyncio.run(ignoring_cancel())
        self.assertEqual(ignoring_ctx.exception.code, "timeout")
        self.assertIn("network_cleanup", ignoring_ctx.exception.evidence)
        self.assertLess(time.monotonic() - started, 1)

    def test_event_and_total_byte_budgets_fail_without_silent_drop(self):
        async def large_event():
            service = FakeNetwork([], warmup={"padding": "x" * 2000})
            source = make_source(FakeDvt(), service, [], max_event_bytes=1024,
                                 max_evidence_bytes=1024)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as event_ctx:
            asyncio.run(large_event())
        self.assertEqual(event_ctx.exception.code, "budget_exceeded")

        async def total_bytes():
            service = FakeNetwork([{PID: native_record()}], warmup={})
            source = make_source(FakeDvt(), service, [], max_event_bytes=1024,
                                 max_evidence_bytes=1024)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as byte_ctx:
            asyncio.run(total_bytes())
        self.assertEqual(byte_ctx.exception.code, "budget_exceeded")

        async def response_limit():
            service = FakeNetwork([{99: native_record(pid=99)}] * 3, warmup={})
            source = make_source(FakeDvt(), service, [], max_observations=3, max_events=4)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as limit_ctx:
            asyncio.run(response_limit())
        self.assertEqual(limit_ctx.exception.code, "budget_exceeded")

    def test_cleanup_exit_and_constructor_validation_are_bounded(self):
        async def hanging_exit():
            service = FakeNetwork([{PID: native_record()}], warmup={}, hang_exit=True)
            source = make_source(FakeDvt(), service, [], stop_timeout_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        started = time.monotonic()
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(hanging_exit())
        self.assertEqual(ctx.exception.code, "cleanup_failed")
        self.assertLess(time.monotonic() - started, 1)
        for pid in (0, -1, True, 1.5, "42"):
            with self.subTest(pid=pid), self.assertRaises(ValueError):
                NetworkSource(FakeDvt(), pid, TARGET, evidence_receiver([]))
        with self.assertRaises(ValueError):
            NetworkSource(FakeDvt(), PID, {}, evidence_receiver([]))

    def test_pinned_sdk_signature_and_default_wrapper_import_without_device_calls(self):
        from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatistics

        signature = inspect.signature(NetworkStatistics)
        self.assertEqual(list(signature.parameters), ["dvt", "pid_list", "interval_ms"])
        self.assertEqual(signature.parameters["interval_ms"].default, 1000)
        self.assertTrue(inspect.iscoroutinefunction(NetworkStatistics.__aenter__))
        self.assertTrue(inspect.iscoroutinefunction(NetworkStatistics._sample_once))
        dvt = FakeDvt()
        wrapper = _default_factory(dvt, [PID], 1000)
        self.assertIsInstance(wrapper.service, NetworkStatistics)
        self.assertIs(wrapper.service.provider, dvt)
        self.assertEqual(dvt.close_calls, 0)

    def test_default_wrapper_retains_warmup_and_empty_replies_without_device(self):
        class ReviewedSdkFake:
            def __init__(self):
                self.service = self
                self.calls = []
                self.responses = iter([{"old": True}, None, {}, {PID: native_record()}])

            async def connect(self):
                self.calls.append("connect")

            async def start_sampling_for_pids_(self, pids):
                self.calls.append(("start", pids))

            async def stop_sampling_for_pids_(self, pids):
                self.calls.append(("stop", pids))

            async def _sample_once(self):
                self.calls.append("sample")
                return next(self.responses)

            async def __aexit__(self, exc_type, exc, tb):
                await self.stop_sampling_for_pids_([PID])

        async def exercise():
            wrapper = _default_factory(FakeDvt(), [PID], 1)
            sdk = ReviewedSdkFake()
            wrapper.service = sdk
            async with wrapper:
                iterator = wrapper.__aiter__()
                later = [await anext(iterator), await anext(iterator), await anext(iterator)]
                await iterator.aclose()
            return wrapper.warmup_sample, later, sdk.calls

        warmup, later, calls = asyncio.run(exercise())
        self.assertEqual(warmup, {"old": True})
        self.assertEqual(later[:2], [None, {}])
        self.assertEqual(later[2][PID]["net.rx.bytes"], 0)
        self.assertEqual(calls.count("sample"), 4)
        self.assertEqual(calls.count(("start", [PID])), 1)
        self.assertEqual(calls.count(("stop", [PID])), 1)


if __name__ == "__main__":
    unittest.main()
