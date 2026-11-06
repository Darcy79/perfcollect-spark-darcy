"""Production adapter and actual worker dispatch with synthetic bottom SDK only."""
import asyncio
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.pmd_worker import dispatch
from perfcollectios.pmd_api import classify_error
from perfcollectios.pmd_transport import PymobiledeviceTransport, BoundedWorkerRunner
from perfcollectios.production import VersionedDvtProviderFactory
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from perfcollectios.timeouts import TimeoutPolicy
from perfcollectios.transport import TransportError
from perfcollectios.dvt_api import perform_dvt_operation
from fake_dvt_sdk import FakeRsdSDK, SERIAL, APP


class SDK(FakeRsdSDK):
    async def list_devices(self):
        return [SimpleNamespace(serial=SERIAL, connection_type="USB")]

    def proxy(self, client):
        calls = self.calls
        class Proxy:
            async def connect(self): calls.append("lookup_connect")
            async def close(self): calls.append("lookup_close")
            async def lookup(self, **kwargs):
                return {APP: {"CFBundleIdentifier": APP, "CFBundleDisplayName": "开发测试🎮",
                              "CFBundleName": "DevTest", "CFBundleVersion": "1"}}
        return Proxy()


class Runner:
    execution = "synthetic"
    connection_type = "USB"
    def __init__(self):
        self.sdks, self.requests = [], []
        self.failure = None
        self.policy = TimeoutPolicy()
        self.sdk_options = {}
        self.target_policy = "debuggable_memory"

    def run(self, operation, device_id, app_id, stop_event, timeout_s):
        if stop_event.is_set(): raise TransportError("cancelled", "synthetic stop")
        sdk = SDK(hang=self.failure == "first_sample", **self.sdk_options)
        if self.failure == "disconnect":
            async def disconnected(**kwargs): raise ConnectionError("synthetic disconnect")
            sdk.connect = disconnected
        self.sdks.append(sdk)
        self.requests.append((operation, timeout_s))
        request = dict(operation=operation, device_id=device_id, app_id=app_id,
                       connection_type="USB", interval_ms=100, batch_size=1,
                       route_policy="auto", target_policy=self.target_policy, timeout_policy=self.policy.as_dict())
        try: return asyncio.run(dispatch(request, sdk))
        except Exception as exc:
            raise TransportError(classify_error(exc), str(exc), evidence=getattr(exc, "evidence", None)) from exc


def adapter(runner):
    factory = VersionedDvtProviderFactory(interval_ms=100, batch_size=1,
                execution="synthetic", runner_factory=lambda: runner, timeout_policy=runner.policy,
                target_policy=runner.target_policy)
    return IOSAdapter(SysmonFootprintTransport(factory, interval_ms=100, batch_size=1,
                        discovery_transport=PymobiledeviceTransport(runner)))


class WorkflowTests(unittest.TestCase):
    def test_discovery_preflight_names_system_capture_stop_and_restart(self):
        runner = Runner(); api = adapter(runner)
        self.assertEqual(api.discover()["devices"][0]["device_id"], SERIAL)
        device = api.preflight(SERIAL)
        self.assertTrue(device["ok"])
        self.assertEqual(device["device"]["os_version"], "26.0")
        self.assertEqual(api.apps(SERIAL)["apps"][0]["label"], "开发测试🎮")
        self.assertTrue(api.preflight(SERIAL, APP)["ok"])
        for number in range(2):
            events = []; stop = threading.Event()
            def emit(event):
                events.append(event)
                if event["event"] == "sample_batch":
                    self.assertIn("owned_rsd_close", runner.sdks[-1].calls)
                    stop.set()
                return {"accepted": True}
            result = api.collect(CaptureRequest("workflow-" + str(number), SERIAL, APP), emit, stop)
            self.assertEqual(result["status"], "cancelled")
            batch = next(e["payload"] for e in events if e["event"] == "sample_batch")
            metric = batch["samples"][0]["metrics"]["memory.phys_footprint_bytes"]
            self.assertEqual((metric["value"], metric["unit"], metric["scope"]), (1048576, "bytes", "process"))
            self.assertEqual(metric["semantic_status"], "synthetic_only")
            self.assertEqual(events[0]["payload"]["limits"]["first_batch_timeout_s"], 30)
        self.assertTrue(all(t == 30 for op, t in runner.requests if op.startswith("dvt")))

    def test_first_sample_deadline_cleanup_disconnect_and_recovery(self):
        runner = Runner(); runner.policy = TimeoutPolicy(first_sample=.03); api = adapter(runner)
        for failure, expected in (("first_sample", "timeout"), ("disconnect", "device_unavailable")):
            runner.failure = failure; events = []
            started = time.monotonic()
            with self.assertRaises(CaptureFailure) as ctx:
                api.collect(CaptureRequest(failure, SERIAL, APP, max_batches=1),
                            lambda e: events.append(e) or {"accepted": True}, threading.Event())
            self.assertEqual(ctx.exception.summary["code"], expected)
            self.assertLess(time.monotonic() - started, 2)
            self.assertFalse(any(e["event"] == "sample_batch" for e in events))
            if failure == "first_sample":
                self.assertIn("owned_rsd_close", runner.sdks[-1].calls)
                diagnostic = next(e["payload"] for e in events if e["event"] == "diagnostic" and e["payload"].get("code") == "timeout")
                self.assertEqual(diagnostic["transport_evidence"]["phase"], "first_sample")
        runner.failure = None
        self.assertEqual(api.collect(CaptureRequest("recovered", SERIAL, APP, max_batches=1),
                         lambda e: {"accepted": True}, threading.Event())["status"], "complete")

    def test_explicit_operation_budgets_and_invalid_policy(self):
        runner = Runner(); api = adapter(runner)
        events = []
        api.collect(CaptureRequest("budgets", SERIAL, APP, max_batches=2, read_timeout_s=7,
                    preflight_timeout_s=11, first_batch_timeout_s=13),
                    lambda e: events.append(e) or {"accepted": True}, threading.Event())
        self.assertEqual(runner.requests, [("dvt_preflight", 11), ("dvt_sample", 13), ("dvt_sample", 7)])
        for value in (0, -1, True, float("nan"), 61):
            with self.assertRaises(ValueError): TimeoutPolicy(rsd=value)

    def test_actual_worker_first_sample_timeout_reports_phase_and_owned_cleanup(self):
        root = Path(__file__).resolve().parents[1]
        runner = BoundedWorkerRunner(command=[sys.executable, str(root / "tests/fake_dvt_worker.py"), "ios26hang"],
            execution="synthetic", cooperative_cancel=True, cooperative_grace_s=4,
            request_options={"interval_ms": 100, "batch_size": 1, "route_policy": "auto",
                             "timeout_policy": TimeoutPolicy(first_sample=.03).as_dict()})
        with self.assertRaises(TransportError) as ctx:
            runner.run("dvt_sample", SERIAL, APP, threading.Event(), 5)
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertEqual(ctx.exception.evidence["phase"], "first_sample")
        self.assertIn("owned_rsd_close", [c["action"] for c in ctx.exception.evidence["cleanup"]])

    def test_rsd_phase_timeout_closes_partial_owner(self):
        sdk = SDK()
        original = sdk.rsd_owner
        def slow_owner(client):
            owner = original(client)
            async def hang(): await asyncio.Event().wait()
            owner.aopen = hang
            return owner
        sdk.rsd_owner = slow_owner
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(perform_dvt_operation(dict(operation="dvt_sample", device_id=SERIAL,
                app_id=APP, connection_type="USB", route_policy="auto", interval_ms=100,
                batch_size=1, timeout_policy=TimeoutPolicy(rsd=.03).as_dict()), sdk))
        self.assertEqual(ctx.exception.evidence["phase"], "rsd")
        self.assertIn("owned_rsd_close", sdk.calls)
        self.assertEqual(sdk.calls[-1], "lockdown_close")

    def test_parent_startup_deadline_without_worker_progress(self):
        runner = BoundedWorkerRunner(command=[sys.executable, "-c", "import time; time.sleep(30)"],
            execution="synthetic", cooperative_cancel=True, cooperative_grace_s=.05,
            request_options={"timeout_policy": TimeoutPolicy(startup=.05).as_dict()})
        started = time.monotonic()
        with self.assertRaises(TransportError) as ctx:
            runner.run("dvt_sample", SERIAL, APP, threading.Event(), 5)
        self.assertEqual(ctx.exception.evidence["deadline_scope"], "startup")
        self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__": unittest.main()
