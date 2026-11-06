"""Synthetic host cases: never evidence that App Store WeChat is readable."""
import asyncio
import threading
import unittest

from test_ios26_workflow import Runner, adapter, SDK, SERIAL, APP
from perfcollectios import CaptureRequest, CaptureFailure
from perfcollectios.dvt_api import perform_dvt_operation
from perfcollectios.transport import TransportError


def row(pid=42, instance="synthetic-instance"):
    return {"Processes": {pid: [pid, 1048576, instance], 999: [999, 999999, "unrelated-renderer"]}}


class HostTests(unittest.TestCase):
    def test_non_debuggable_host_has_explicit_block_and_no_sample(self):
        runner = Runner(); runner.sdk_options = {"debuggable": False}; api = adapter(runner)
        result = api.preflight(SERIAL, APP)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "permission_denied")
        self.assertEqual(result["evidence"]["phase"], "target_permission")
        self.assertFalse(result["evidence"]["target_permissions"]["debuggable"])
        self.assertFalse(result["evidence"]["performance_available"])
        self.assertNotIn("tap_start", runner.sdks[-1].calls)
        self.assertIn("owned_rsd_close", runner.sdks[-1].calls)
        events = []
        with self.assertRaises(CaptureFailure):
            api.collect(CaptureRequest("host-blocked", SERIAL, APP),
                        lambda e: events.append(e) or {"accepted": True}, threading.Event())
        failure = next(e["payload"] for e in events if e["event"] == "diagnostic" and e["payload"].get("code") == "permission_denied")
        self.assertEqual(failure["transport_evidence"]["phase"], "target_permission")
        self.assertFalse(any(e["event"] == "sample_batch" for e in events))

    def test_pid_change_during_native_batch_fails_and_cleans_owned_tunnel(self):
        sdk = SDK(pids=[42, 43])
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(perform_dvt_operation(dict(operation="dvt_sample", device_id=SERIAL,
                app_id=APP, route_policy="auto", interval_ms=100, batch_size=1), sdk))
        self.assertEqual(ctx.exception.code, "target_disappeared")
        self.assertIn("owned_rsd_close", sdk.calls)

    def test_host_restart_between_batches_needs_new_session(self):
        for pid, instance in ((43, "restarted"), (42, "reused-pid-new-instance")):
            runner = Runner(); api = adapter(runner); events = []
            def emit(event):
                events.append(event)
                if event["event"] == "sample_batch":
                    runner.sdk_options = {"pids": [pid], "rows": [row(pid, instance)]}
                return {"accepted": True}
            with self.assertRaises(CaptureFailure) as ctx:
                api.collect(CaptureRequest("host-restart", SERIAL, APP, max_batches=2), emit, threading.Event())
            self.assertEqual(ctx.exception.summary["code"], "target_disappeared")
            self.assertEqual(sum(e["event"] == "sample_batch" for e in events), 1)
            self.assertEqual(api.collect(CaptureRequest("new-session", SERIAL, APP, max_batches=1),
                lambda e: {"accepted": True}, threading.Event())["status"], "complete")

    def test_same_host_observation_cannot_identify_mini_program_switch_or_renderer(self):
        runner = Runner(); runner.sdk_options = {"rows": [row()]}; api = adapter(runner); events = []
        # Two test episodes can have identical host observations; no mini-program switch
        # signal exists in this input. Do not invent one from PID, a label or another PID.
        api.collect(CaptureRequest("host-two-episodes", SERIAL, APP, max_batches=2),
                    lambda e: events.append(e) or {"accepted": True}, threading.Event())
        for event in events:
            if event["event"] != "sample_batch": continue
            sample = event["payload"]["samples"][0]
            attribution = sample["target"]["attribution"]
            self.assertEqual(attribution["owner_bundle_id"], APP)
            self.assertIsNone(attribution["mini_program_id"])
            self.assertIsNone(attribution["render_process_id"])
            self.assertEqual(attribution["mini_program_switch_detection"], "unavailable")
            self.assertEqual(sample["metrics"]["memory.phys_footprint_bytes"]["value"], 1048576)
        gates = api.describe()["target_capabilities"]
        self.assertEqual(gates["store_host"]["state"], "blocked_when_not_debuggable")
        self.assertEqual(gates["mini_program"]["state"], "unsupported_attribution")


if __name__ == "__main__": unittest.main()
