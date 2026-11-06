import copy
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import CaptureRequest, CaptureFailure, IOSAdapter, describe
from perfcollectios.core import MAX_BYTES, encoded
from perfcollectios.synthetic import SyntheticTransport, DEVICE, APP
from perfcollectios.transport import TransportError

FIXTURE = ROOT / "fixtures" / "synthetic" / "normal.json"
CLOCK = lambda: (123456789, "2026-10-17T00:00:00+00:00")


def request(session="platform-supplied-session", **kwargs):
    return CaptureRequest(session, DEVICE, APP, **kwargs)


class HarnessTransport(SyntheticTransport):
    def __init__(self, mutate=None, *, read_error=None, close_error=False, on_read=None, preflight_error=None):
        super().__init__(FIXTURE, clock=CLOCK)
        self.mutate = mutate
        self.read_error = read_error
        self.close_error = close_error
        self.on_read = on_read
        self.preflight_error = preflight_error
        self.handles = []

    def preflight(self, *args):
        if self.preflight_error:
            return {"ok": False, "code": self.preflight_error, "reason": "injected preflight failure"}
        return super().preflight(*args)

    def create_capture(self, req):
        inner = super().create_capture(req)
        owner = self
        class Handle:
            reads = 0
            closed = False
            def read_batch(self, stop, timeout):
                self.reads += 1
                if owner.read_error:
                    raise TransportError(owner.read_error, "injected read failure")
                raw = inner.read_batch(stop, timeout)
                if raw is not None and owner.mutate:
                    raw = owner.mutate(raw, self.reads)
                if owner.on_read:
                    owner.on_read(stop)
                return raw
            def close(self):
                self.closed = True
                inner.close()
                if owner.close_error:
                    raise RuntimeError("injected close failure")
        handle = Handle()
        self.handles.append(handle)
        return handle


def mutate_rows(fn):
    def mutate(raw, batch):
        data = json.loads(raw.raw)
        fn(data, batch)
        # Deliberately permits NaN to exercise rejection of hostile evidence.
        return replace(raw, raw=json.dumps(data))
    return mutate


class CoreTests(unittest.TestCase):
    def run_capture(self, transport=None, *, req=None, stop=None, emit=None):
        transport = transport or HarnessTransport()
        events = []
        def receive(event):
            events.append(copy.deepcopy(event))
            return {"durable": True}
        summary = IOSAdapter(transport).collect(req or request(), emit or receive, stop or threading.Event())
        return summary, events, transport

    def fail_capture(self, transport, code):
        events = []
        def emit(event):
            events.append(copy.deepcopy(event))
            return {"accepted": True}
        with self.assertRaises(CaptureFailure) as ctx:
            IOSAdapter(transport).collect(request(), emit, threading.Event())
        self.assertEqual(ctx.exception.summary["code"], code)
        self.assertTrue(ctx.exception.summary["terminal_delivered"])
        self.assertEqual(events[-1]["payload"]["status"], "failed")
        self.assertEqual(events[-1]["event"], "session_end")
        self.assertTrue(all(h.closed for h in transport.handles))
        return events, ctx.exception.summary

    def test_describe_pure_and_default_unavailable(self):
        adapter = IOSAdapter()
        self.assertEqual(describe(), adapter.describe())
        self.assertFalse(describe()["real_device_support"])
        first = adapter.describe()
        first["metrics"].clear()
        self.assertTrue(adapter.describe()["metrics"])
        self.assertEqual(adapter.discover()["code"], "tool_unavailable")
        self.assertEqual(adapter.apps("some-phone")["apps"], [])
        self.assertFalse(adapter.preflight("some-phone")["ok"])

    def test_normal_full_lifecycle_metadata_and_missing_values(self):
        summary, events, transport = self.run_capture()
        self.assertEqual((summary["status"], summary["sample_count"], summary["batch_count"]), ("complete", 5, 2))
        self.assertTrue(summary["terminal_delivered"])
        self.assertEqual([e["event_seq"] for e in events], list(range(5)))
        self.assertEqual([e["event"] for e in events], ["session_info", "diagnostic", "sample_batch", "sample_batch", "session_end"])
        for event in events:
            self.assertEqual(event["platform"], "ios")
            self.assertEqual(event["session_id"], request().session_id)
            self.assertLessEqual(len(encoded(event)), MAX_BYTES)
        batch = events[2]["payload"]
        self.assertEqual(batch["host_received_monotonic_ns"], 123456789)
        self.assertEqual(batch["raw_evidence"]["provenance"], "synthetic")
        raw = json.loads(batch["raw_evidence"]["text"])
        self.assertEqual(raw["samples"][1]["metrics"], batch["samples"][1]["metrics"])
        metric = batch["samples"][1]["metrics"]["memory.footprint_bytes"]
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["quality"], "missing")
        self.assertTrue(metric["reason"])
        self.assertEqual(metric["semantic_status"], "synthetic_only")
        self.assertNotIn("pss", str(metric).lower())
        target = batch["samples"][0]["target"]
        self.assertIsNone(target["process_id"])
        self.assertTrue(target["process_instance"]["reason"])
        self.assertTrue(transport.handles[0].closed)

    def test_discovery_preflight_apps_never_silently_select_other_target(self):
        adapter = IOSAdapter(SyntheticTransport(FIXTURE))
        self.assertEqual(adapter.discover()["devices"][0]["state"], "synthetic")
        self.assertTrue(adapter.preflight(DEVICE, APP)["ok"])
        self.assertEqual(adapter.preflight("other", APP)["code"], "device_unavailable")
        self.assertEqual(adapter.preflight(DEVICE, "other")["code"], "target_disappeared")
        self.assertEqual(adapter.apps(DEVICE)["apps"][0]["app_id"], APP)
        stop = threading.Event(); stop.set()
        self.assertEqual(adapter.discover(stop)["code"], "cancelled")
        self.assertEqual(adapter.apps(DEVICE, stop)["apps"], [])

    def test_repeated_calls_are_isolated_and_deterministic(self):
        transport = HarnessTransport()
        one = self.run_capture(transport)[1]
        two = self.run_capture(transport)[1]
        self.assertEqual(one, two)
        self.assertEqual(len(transport.handles), 2)
        other = self.run_capture(transport, req=request("second-session"))[1]
        self.assertNotEqual(one[2]["payload"]["batch_id"], other[2]["payload"]["batch_id"])

    def test_preflight_failure_classes(self):
        for code in ("tool_unavailable", "unauthorized", "permission_denied", "device_unavailable", "target_disappeared", "timeout"):
            with self.subTest(code=code):
                events, summary = self.fail_capture(HarnessTransport(preflight_error=code), code)
                self.assertEqual(summary["sample_count"], 0)
                self.assertFalse(any(e["event"] == "sample_batch" for e in events))

    def test_source_failure_and_cleanup(self):
        self.fail_capture(HarnessTransport(read_error="timeout"), "timeout")

    def test_failure_in_later_batch_preserves_prior_admission_only(self):
        def fail(raw, number):
            if number == 2:
                raise TransportError("permission_denied", "synthetic second batch denied")
            return raw
        _, summary = self.fail_capture(HarnessTransport(fail), "permission_denied")
        self.assertEqual((summary["sample_count"], summary["batch_count"]), (3, 1))

    def test_cleanup_failure_precedes_terminal(self):
        events, _ = self.fail_capture(HarnessTransport(close_error=True), "cleanup_failed")
        self.assertEqual(events[-1]["payload"]["cleanup"], "failed")

    def test_stop_before_open(self):
        stop = threading.Event(); stop.set()
        summary, events, transport = self.run_capture(stop=stop)
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(summary["sample_count"], 0)
        self.assertFalse(transport.handles)
        self.assertEqual(events[-1]["payload"]["status"], "cancelled")

    def test_stop_during_read_discards_unsubmitted_batch(self):
        summary, events, transport = self.run_capture(HarnessTransport(on_read=lambda stop: stop.set()))
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(summary["sample_count"], 0)
        self.assertTrue(transport.handles[0].closed)

    def test_stop_after_first_admission_stops_production(self):
        stop = threading.Event()
        events = []
        def emit(event):
            events.append(event)
            if event["event"] == "sample_batch":
                stop.set()
            return {"durable": True}
        summary, _, transport = self.run_capture(stop=stop, emit=emit)
        self.assertEqual(summary["sample_count"], 3)
        self.assertEqual(summary["status"], "cancelled")
        self.assertEqual(transport.handles[0].reads, 1)
        self.assertEqual(events[-1]["event"], "session_end")

    def test_batch_limit_does_not_read_ahead(self):
        summary, _, transport = self.run_capture(req=request(max_batches=1))
        self.assertEqual(summary["sample_count"], 3)
        self.assertEqual(transport.handles[0].reads, 1)

    def test_sync_backpressure_no_read_ahead(self):
        entered, release = threading.Event(), threading.Event()
        transport = HarnessTransport()
        errors = []
        def emit(event):
            if event["event"] == "sample_batch":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test barrier timeout")
            return {"accepted": True}
        def work():
            try:
                self.run_capture(transport, emit=emit)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=work)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(transport.handles[0].reads, 1)
        finally:
            release.set()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)

    def test_emit_rejections_and_exceptions_stop_and_cleanup(self):
        for outcome in (None, False, {"accepted": False}, {"ok": False}, {"durable": False}, "raise"):
            with self.subTest(outcome=outcome):
                transport = HarnessTransport()
                calls = []
                def emit(event):
                    calls.append(event["event"])
                    if event["event"] == "sample_batch":
                        if outcome == "raise":
                            raise OSError("disk full")
                        return outcome
                    return {"accepted": True}
                with self.assertRaises(CaptureFailure) as ctx:
                    self.run_capture(transport, emit=emit)
                self.assertEqual(ctx.exception.summary["code"], "emit_failed")
                self.assertFalse(ctx.exception.summary["terminal_delivered"])
                self.assertEqual(ctx.exception.summary["sample_count"], 0)
                self.assertEqual(calls[-1], "sample_batch")
                self.assertEqual(transport.handles[0].reads, 1)
                self.assertTrue(transport.handles[0].closed)

    def test_emit_failure_on_info_opens_nothing(self):
        transport = HarnessTransport()
        with self.assertRaises(CaptureFailure):
            self.run_capture(transport, emit=lambda _: None)
        self.assertFalse(transport.handles)

    def test_end_emit_failure_not_success(self):
        def emit(event):
            return {"accepted": event["event"] != "session_end"}
        with self.assertRaises(CaptureFailure) as ctx:
            self.run_capture(emit=emit)
        self.assertEqual(ctx.exception.summary["sample_count"], 5)
        self.assertFalse(ctx.exception.summary["terminal_delivered"])

    def test_accepted_is_distinct_from_durable(self):
        summary, _, _ = self.run_capture(emit=lambda e: {"accepted": True, "durable": False})
        self.assertEqual(summary["sample_count"], 5)
        self.assertTrue(summary["terminal_delivered"])

    def test_unknown_source_semantics_require_reason(self):
        self.fail_capture(HarnessTransport(mutate_rows(lambda d, b: d["samples"][0]["metrics"]["memory.footprint_bytes"].update(unit="unknown", reason=None))), "invalid_batch")

    def test_malformed_raw_and_bad_receipt_time(self):
        for mutate in (lambda raw, _: replace(raw, raw="not-json"),
                       lambda raw, _: replace(raw, raw=None),
                       lambda raw, _: replace(raw, host_received_utc="2026-10-17T00:00:00"),
                       lambda raw, _: replace(raw, host_received_monotonic_ns=-1)):
            self.fail_capture(HarnessTransport(mutate), "invalid_batch")

    def test_timestamp_regression_rejects_whole_batch(self):
        def regress(data, batch):
            if batch == 2:
                data["samples"][1]["source_timestamp"]["value"] = -1
        events, summary = self.fail_capture(HarnessTransport(mutate_rows(regress)), "source_time_regressed")
        self.assertEqual(summary["sample_count"], 3)
        self.assertEqual(len([e for e in events if e["event"] == "sample_batch"]), 1)

    def test_source_clock_change_rejected(self):
        def change(data, batch):
            data["samples"][1]["source_timestamp"]["clock_domain"] = "other"
        self.fail_capture(HarnessTransport(mutate_rows(change)), "source_clock_changed")

    def test_invalid_semantics_missing_reason_nan_and_target(self):
        mutations = [
            lambda d: d["samples"][0]["target"]["process_instance"].pop("reason"),
            lambda d: d["samples"][0]["source_timestamp"].pop("unit"),
            lambda d: d["samples"][0]["metrics"]["memory.footprint_bytes"].pop("source_version"),
            lambda d: d["samples"][1]["metrics"]["memory.footprint_bytes"].update(reason=None),
            lambda d: d["samples"][0]["metrics"]["memory.footprint_bytes"].update(value=float("nan")),
            lambda d: d["samples"][0]["metrics"]["memory.footprint_bytes"].update(semantic_status="verified"),
            lambda d: d["samples"][0]["target"].update(process_id=-1),
        ]
        for index, mutation in enumerate(mutations):
            with self.subTest(index=index):
                _, summary = self.fail_capture(HarnessTransport(mutate_rows(lambda d, b: mutation(d))), "invalid_batch")
                self.assertEqual(summary["sample_count"], 0)
        self.fail_capture(HarnessTransport(mutate_rows(lambda d, b: d["samples"][0]["target"].update(app_id="other"))), "target_disappeared")

    def test_batch_sample_budget_not_silent_truncation(self):
        def enlarge(data, batch):
            data["samples"] = [copy.deepcopy(data["samples"][0]) for _ in range(11)]
        _, summary = self.fail_capture(HarnessTransport(mutate_rows(enlarge)), "invalid_batch")
        self.assertEqual(summary["sample_count"], 0)

    def test_raw_and_total_encoded_event_byte_budgets(self):
        self.fail_capture(HarnessTransport(lambda raw, _: replace(raw, raw="x" * (MAX_BYTES + 1))), "budget_exceeded")
        def big(raw, batch):
            data = json.loads(raw.raw)
            data["padding"] = ""
            base = json.dumps(data)
            data["padding"] = "x" * (MAX_BYTES - 1000 - len(base.encode("utf-8")))
            return replace(raw, raw=json.dumps(data))
        # Raw fits, but event includes raw + parsed rows/metadata, so entire event must fail.
        events, summary = self.fail_capture(HarnessTransport(big), "budget_exceeded")
        self.assertEqual(summary["sample_count"], 0)
        self.assertTrue(all(len(encoded(e)) <= MAX_BYTES for e in events))

    def test_request_limits(self):
        for kwargs in ({"max_batches": 0}, {"max_batches": True}, {"read_timeout_s": float("nan")},
                       {"read_timeout_s": 61}, {"target_generation": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                request(**kwargs)
        with self.assertRaises(ValueError):
            request("")

    def test_parallel_calls_have_no_shared_counts_or_handles(self):
        transport = HarnessTransport()
        adapter = IOSAdapter(transport)
        results, errors = [], []
        def work(session):
            try:
                results.append(adapter.collect(request(session), lambda e: {"accepted": True}, threading.Event()))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=work, args=(f"session-{i}",)) for i in range(2)]
        for t in threads: t.start()
        for t in threads: t.join(4)
        self.assertFalse(errors)
        self.assertEqual([r["sample_count"] for r in results], [5, 5])
        self.assertEqual(len(transport.handles), 2)
        self.assertTrue(all(h.closed for h in transport.handles))


if __name__ == "__main__":
    unittest.main()
