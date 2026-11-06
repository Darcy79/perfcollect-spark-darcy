"""Ordinary sysmon request path with fake remote authorization; no phone claims."""
import asyncio
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_ios26_workflow import Runner, adapter, SDK, SERIAL, APP
from test_host_attribution import row
from perfcollectios import CaptureRequest, CaptureFailure
from perfcollectios.dvt_api import perform_dvt_operation
from perfcollectios.production import create_sysmon_observation_transport, create_production_transport
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.transport import TransportError


def request(**options):
    return dict(operation="dvt_sample", device_id=SERIAL, app_id=APP, route_policy="auto",
                interval_ms=100, batch_size=1, target_policy="sysmon_observe", **options)


class ObservationTests(unittest.TestCase):
    def test_non_debuggable_sdk_only_calls_service_observation(self):
        sdk = SDK(debuggable=False)
        original = sdk.process_control
        def control(dvt):
            result = original(dvt)
            async def forbidden(*args): raise AssertionError("No debug/task/attach operation allowed")
            result.is_debuggable = result.launch = result.signal = result.kill = forbidden
            return result
        sdk.process_control = control
        result = asyncio.run(perform_dvt_operation(request(), sdk))["envelope"]
        self.assertEqual(result["observations"][0]["row"]["Processes"][42][1], 1048576)
        self.assertIn("tap_start", sdk.calls)
        self.assertFalse(any(isinstance(c, tuple) and c[0] == "debuggable" for c in sdk.calls))
        self.assertEqual(result["readiness"]["target_permissions"]["status"], "not_required_for_sysmon_request")
        self.assertEqual(result["readiness"]["metric_visibility"], "native_target_rows_observed")
        self.assertIn("owned_rsd_close", sdk.calls)

    def test_production_adapter_observation_preflight_is_not_visibility_proof(self):
        runner = Runner(); runner.target_policy = "sysmon_observe"
        runner.sdk_options = {"debuggable": False, "rows": [row()]}; api = adapter(runner)
        check = api.preflight(SERIAL, APP)
        self.assertTrue(check["ok"])
        self.assertEqual(check["metric_visibility"], "not_tested_until_native_sample")
        self.assertNotIn("tap_start", runner.sdks[-1].calls)
        events = []
        api.collect(CaptureRequest("ordinary-observation", SERIAL, APP, max_batches=1),
                    lambda e: events.append(e) or {"accepted": True}, threading.Event())
        sample = next(e["payload"]["samples"][0] for e in events if e["event"] == "sample_batch")
        self.assertEqual(sample["metrics"]["memory.phys_footprint_bytes"]["value"], 1048576)
        self.assertIsNone(sample["target"]["attribution"]["mini_program_id"])
        self.assertEqual(sample["target"]["observation_policy"], "sysmon_observe")
        self.assertIsNone(sample["target"]["attribution"]["render_process_id"])

    def test_remote_denial_missing_schema_absent_target_and_mismatched_pid_fail(self):
        cases = [({"fail": "tap_permission"}, "permission_denied"),
                 ({"fail": "schema"}, "source_semantics_unknown"),
                 ({"rows": [{"Processes": {43: [43, 123, "other"]}}]}, "source_semantics_unknown"),
                 ({"rows": [{"Processes": {42: [43, 123, "wrong"]}}]}, "protocol_error")]
        for options, expected in cases:
            runner = Runner(); runner.target_policy = "sysmon_observe"
            runner.sdk_options = {"debuggable": False, **options}; api = adapter(runner); events = []
            with self.subTest(expected=expected), self.assertRaises(CaptureFailure) as ctx:
                api.collect(CaptureRequest("remote-failure", SERIAL, APP, max_batches=1),
                            lambda e: events.append(e) or {"accepted": True}, threading.Event())
            self.assertEqual(ctx.exception.summary["code"], expected)
            self.assertFalse(any(e["event"] == "sample_batch" for e in events))
            self.assertIn("owned_rsd_close", runner.sdks[-1].calls)
            if expected == "permission_denied":
                diagnostic = next(e["payload"] for e in events if e["event"] == "diagnostic" and e["payload"].get("code") == expected)
                self.assertEqual(diagnostic["transport_evidence"]["authorization"], "remote_denied")

    def test_null_native_metric_stays_null_and_strict_policy_still_blocks(self):
        sdk = SDK(debuggable=False, rows=[{"Processes": {42: [42, None, "host"]}}])
        reply = asyncio.run(perform_dvt_operation(request(), sdk))
        self.assertIsNone(reply["envelope"]["observations"][0]["row"]["Processes"][42][1])
        self.assertEqual(reply["envelope"]["readiness"]["metric_observation"]["non_null_rows"], 0)
        runner = Runner(); runner.target_policy = "sysmon_observe"
        runner.sdk_options = {"debuggable": False, "rows": [{"Processes": {42: [42, None, "host"]}}]}
        events = []
        adapter(runner).collect(CaptureRequest("null-native-value", SERIAL, APP, max_batches=1),
                               lambda e: events.append(e) or {"accepted": True}, threading.Event())
        metric = next(e["payload"]["samples"][0]["metrics"]["memory.phys_footprint_bytes"]
                      for e in events if e["event"] == "sample_batch")
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["quality"], "missing")
        self.assertEqual(metric["availability"], "temporarily_unavailable")
        strict = request(); strict["target_policy"] = "debuggable_memory"
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(perform_dvt_operation(strict, SDK(debuggable=False)))
        self.assertEqual(ctx.exception.code, "permission_denied")

    def test_explicit_constructor_is_pure_and_invalid_policy_is_rejected(self):
        with patch("subprocess.Popen", side_effect=AssertionError("no worker")):
            description = create_sysmon_observation_transport().describe()
            self.assertFalse(description["requires_debuggable_target"])
            self.assertEqual(description["target_policy"], "sysmon_observe")
            self.assertFalse(description["real_device_support"])
            self.assertEqual(create_production_transport().describe()["target_policy"], "debuggable_memory")
            self.assertFalse(create_production_transport(legacy_ios16_only=True,
                             target_policy="sysmon_observe").describe()["requires_debuggable_target"])
        with self.assertRaises(ValueError): create_production_transport(target_policy="bypass")
        with self.assertRaises(TransportError):
            asyncio.run(perform_dvt_operation({**request(), "target_policy": "bypass"}, SDK()))

    def test_real_worker_protocol_carries_observation_policy_and_remote_denial(self):
        for mode, expected in (("ios26observe", None), ("ios26denied", "permission_denied")):
            runner = BoundedWorkerRunner(command=[sys.executable, str(Path(__file__).with_name("fake_dvt_worker.py")), mode],
                execution="synthetic", cooperative_cancel=True, request_options={"interval_ms":100,
                "batch_size":1, "route_policy":"auto", "target_policy":"sysmon_observe"})
            if expected:
                with self.assertRaises(TransportError) as ctx:
                    runner.run("dvt_sample", SERIAL, APP, threading.Event(), 5)
                self.assertEqual(ctx.exception.code, expected)
                self.assertEqual(ctx.exception.evidence["authorization"], "remote_denied")
            else:
                reply = runner.run("dvt_sample", SERIAL, APP, threading.Event(), 5)
                self.assertEqual(reply["data"]["envelope"]["readiness"]["target_policy"], "sysmon_observe")


if __name__ == "__main__": unittest.main()
