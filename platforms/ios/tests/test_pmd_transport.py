"""All client responses and worker stdout in this file are synthetic.

Verifies our integration against reviewed method signatures, not SDK/device accuracy.
"""
import asyncio
import copy
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import CaptureRequest, CaptureFailure, IOSAdapter
from perfcollectios.pmd_api import SDK_VERSION, MAX_IPC_BYTES, APP_ATTRIBUTES, PmdSDK, classify_error, perform_operation
from perfcollectios.pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
from perfcollectios.pmd_worker import dispatch
from perfcollectios.transport import TransportError

SERIAL = "FAKE-USB-ONLY"
APP = "invalid.perfcollect.fake"
APPS = {APP: {"CFBundleIdentifier": APP, "CFBundleDisplayName": "Synthetic App", "CFBundleVersion": "1"},
        "invalid.other": {"CFBundleIdentifier": "invalid.other", "CFBundleName": "Other Fake"}}


class FakeSDK:
    execution = "synthetic"
    source_version = "fake-client/synthetic-v1"

    def __init__(self, *, paired=True, udid=SERIAL, apps=None, fail=None, close_fail=False):
        self.calls = []
        self.mapping = copy.deepcopy(APPS if apps is None else apps)
        self.fail = fail
        self.close_fail = close_fail
        self.client = SimpleNamespace(udid=udid, paired=paired,
                                      service=SimpleNamespace(mux_device=SimpleNamespace(connection_type="USB", serial=SERIAL)),
                                      all_values={"ProductType": "FAKE-MODEL", "ProductVersion": "synthetic", "BuildVersion": "fake"})
        async def client_close():
            self.calls.append("client_close")
        self.client.close = client_close

    async def list_devices(self):
        self.calls.append("list_devices")
        return [SimpleNamespace(serial=SERIAL, connection_type="USB"),
                SimpleNamespace(serial="FAKE-WIFI-IGNORED", connection_type="Network")]

    async def connect(self, **kwargs):
        self.calls.append(("connect", kwargs))
        return self.client

    def proxy(self, client):
        owner = self
        class Proxy:
            async def connect(self):
                owner.calls.append("service_connect")
                if owner.fail == "connect":
                    raise RuntimeError("synthetic partial open")
            async def lookup(self, *, options):
                owner.calls.append(("lookup", options))
                if owner.fail == "lookup":
                    raise RuntimeError("synthetic lookup error")
                return owner.mapping
            async def close(self):
                owner.calls.append("service_close")
                if owner.close_fail:
                    raise RuntimeError("synthetic close failure")
        return Proxy()


class FakeRunner:
    execution = "synthetic"
    def __init__(self, factory=FakeSDK):
        self.factory = factory
        self.instances = []
    def run(self, operation, device_id, app_id, stop_event, timeout_s):
        if stop_event.is_set():
            raise TransportError("cancelled", "synthetic cancellation")
        sdk = self.factory()
        self.instances.append(sdk)
        return asyncio.run(dispatch({"operation": operation, "device_id": device_id, "app_id": app_id}, sdk))


class SDKBoundaryTests(unittest.TestCase):
    def operate(self, sdk, operation="sample", app=APP):
        return asyncio.run(perform_operation({"operation": operation, "device_id": SERIAL, "app_id": app}, sdk))

    def test_no_import_or_device_access_in_constructor_describe(self):
        with patch("subprocess.Popen", side_effect=AssertionError("must not spawn")), \
             patch("importlib.metadata.version", side_effect=AssertionError("pure describe must not probe")):
            transport = PymobiledeviceTransport()
            adapter = IOSAdapter(transport)
            self.assertFalse(adapter.describe()["real_device_support"])
            self.assertEqual(adapter.describe()["supported_ios_versions"], "unknown; no device versions validated")
            handle = transport.create_capture(CaptureRequest("session", SERIAL, APP))
            handle.close(); handle.close()

    def test_pin_is_checked_before_import_or_connection(self):
        with patch("importlib.metadata.version", side_effect=importlib.metadata.PackageNotFoundError):
            with self.assertRaises(TransportError) as ctx:
                PmdSDK()
            self.assertEqual(ctx.exception.code, "tool_unavailable")
        with patch("importlib.metadata.version", return_value="999.0"):
            with self.assertRaises(TransportError) as ctx:
                PmdSDK()
            self.assertEqual(ctx.exception.code, "unsupported_version")

    def test_reviewed_sdk_binding_and_frame_limit_using_synthetic_modules(self):
        modules = {}
        for name in ("usbmux", "lockdown", "services.installation_proxy", "service_connection"):
            modules["pymobiledevice3." + name] = ModuleType("pymobiledevice3." + name)
        modules["pymobiledevice3.usbmux"].list_devices = object()
        modules["pymobiledevice3.usbmux"].MuxConnection = type("FakeMux", (), {
            "_recv_exactly": staticmethod(lambda *args: None), "_recv_packet": staticmethod(lambda *args: None)})
        modules["pymobiledevice3.lockdown"].create_using_usbmux = object()
        modules["pymobiledevice3.services.installation_proxy"].InstallationProxyService = object()
        connection = type("SyntheticServiceConnection", (), {"max_frame_size": 999})
        modules["pymobiledevice3.service_connection"].ServiceConnection = connection
        with patch.dict(sys.modules, modules), patch("importlib.metadata.version", return_value=SDK_VERSION):
            sdk = PmdSDK()
            self.assertIs(sdk.connect, modules["pymobiledevice3.lockdown"].create_using_usbmux)
            self.assertEqual(connection.max_frame_size, MAX_IPC_BYTES)

    def test_explicit_usb_no_autopair_read_only_lookup_and_close(self):
        sdk = FakeSDK()
        data = self.operate(sdk)
        self.assertEqual(data["lookup_result"], APPS)
        self.assertIn(("connect", {"serial": SERIAL, "connection_type": "USB", "autopair": False, "pair_timeout": 0}), sdk.calls)
        self.assertIn(("lookup", {"ApplicationType": "User", "ReturnAttributes": list(APP_ATTRIBUTES)}), sdk.calls)
        self.assertEqual(sdk.calls[-2:], ["service_close", "client_close"])
        self.assertFalse(data["developer_services_required"])

    def test_unpaired_does_not_pair_or_open_service(self):
        sdk = FakeSDK(paired=False)
        with self.assertRaises(TransportError) as ctx:
            self.operate(sdk)
        self.assertEqual(ctx.exception.code, "unauthorized")
        self.assertNotIn("service_connect", sdk.calls)
        self.assertEqual(sdk.calls[-1], "client_close")

    def test_wrong_identity_missing_target_and_missing_result(self):
        for sdk, code in ((FakeSDK(udid="OTHER"), "device_unavailable"),
                          (FakeSDK(apps={}), "target_disappeared"), (FakeSDK(apps=[]), "protocol_error")):
            with self.subTest(code=code), self.assertRaises(TransportError) as ctx:
                self.operate(sdk)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(sdk.calls[-1], "client_close")

    def test_partial_service_failure_lookup_failure_and_cleanup_failure(self):
        for fail in ("connect", "lookup"):
            sdk = FakeSDK(fail=fail)
            with self.assertRaises(RuntimeError):
                self.operate(sdk)
            self.assertEqual(sdk.calls[-2:], ["service_close", "client_close"])
        sdk = FakeSDK(close_fail=True)
        with self.assertRaises(TransportError) as ctx:
            self.operate(sdk)
        self.assertEqual(ctx.exception.code, "cleanup_failed")
        self.assertEqual(sdk.calls[-1], "client_close")

    def test_discovery_does_not_query_trust_and_filters_network(self):
        sdk = FakeSDK()
        data = self.operate(sdk, "discover")
        self.assertEqual(sdk.calls, ["list_devices"])
        self.assertEqual(len(data["devices"]), 1)
        self.assertEqual(data["devices"][0]["paired"], "unknown")
        self.assertEqual(data["devices"][0]["state"], "discovered")

    def test_sdk_exception_classification_not_message_guessing(self):
        for name, code in (("NotPairedError", "unauthorized"), ("PasscodeRequiredError", "unauthorized"),
                           ("AccessDeniedError", "permission_denied"), ("DeviceNotFoundError", "device_unavailable"),
                           ("StartServiceError", "service_unavailable"), ("AppNotInstalledError", "target_disappeared"),
                           ("AppInstallError", "protocol_error"), ("ProtocolError", "protocol_error")):
            self.assertEqual(classify_error(type(name, (Exception,), {})("synthetic")), code)
        self.assertEqual(classify_error(RuntimeError("permission denied")), "internal_error")
        self.assertEqual(classify_error(TimeoutError()), "timeout")

    def test_application_mismatched_bundle_is_not_silently_retargeted(self):
        sdk = FakeSDK(apps={APP: {"CFBundleIdentifier": "wrong"}})
        with self.assertRaises(TransportError) as ctx:
            self.operate(sdk)
        self.assertEqual(ctx.exception.code, "protocol_error")


class TransportTests(unittest.TestCase):
    def test_discovery_preflight_apps_field_mapping(self):
        runner = FakeRunner()
        adapter = IOSAdapter(PymobiledeviceTransport(runner, sample_interval_s=0))
        self.assertEqual(adapter.discover()["devices"][0]["serial"], SERIAL)
        self.assertEqual(adapter.preflight(SERIAL, APP)["device"]["os_version"], "synthetic")
        apps = adapter.apps(SERIAL)["apps"]
        self.assertEqual(apps[0]["pkg"], APP)
        self.assertEqual(apps[0]["label"], "Synthetic App")
        self.assertIsNone(apps[0]["foreground"])
        self.assertEqual(apps[1]["label"], "Other Fake")
        self.assertEqual(len(runner.instances), 3)

    def test_sample_count_semantics_native_evidence_host_clock_and_session_isolation(self):
        runner = FakeRunner()
        adapter = IOSAdapter(PymobiledeviceTransport(runner, sample_interval_s=0))
        for session in ("first", "second"):
            events = []
            summary = adapter.collect(CaptureRequest(session, SERIAL, APP, max_batches=2),
                                      lambda e: events.append(e) or {"accepted": True}, threading.Event())
            self.assertEqual(summary["sample_count"], 2)
            batch = events[2]["payload"]
            sample = batch["samples"][0]
            metric = sample["metrics"]["inventory.visible_user_app_count"]
            self.assertEqual(metric["value"], 2)
            self.assertEqual(metric["unit"], "count")
            self.assertEqual(metric["source"], "synthetic_fixture")
            self.assertEqual(metric["semantic_status"], "synthetic_only")
            self.assertEqual(sample["source_timestamp"]["clock_domain"], "host.monotonic.worker_result_receipt")
            self.assertEqual(sample["source_timestamp"]["value"], batch["host_received_monotonic_ns"])
            self.assertEqual(json.loads(batch["raw_evidence"]["text"])["native_evidence"]["lookup_result"], APPS)
            self.assertEqual(events[0]["event_seq"], 0)
            self.assertEqual(events[0]["payload"]["capabilities"]["execution"], "synthetic")
        self.assertEqual(len(runner.instances), 6)  # independent preflight + two snapshots per session

    def test_default_adapter_never_selects_real_or_synthetic_transport(self):
        self.assertEqual(IOSAdapter().discover()["code"], "tool_unavailable")

    def test_failed_preflight_visible_not_empty_success(self):
        runner = FakeRunner(lambda: FakeSDK(paired=False))
        transport = PymobiledeviceTransport(runner, sample_interval_s=0)
        self.assertEqual(transport.preflight(SERIAL, APP, threading.Event(), 1)["code"], "unauthorized")
        self.assertFalse(transport.apps(SERIAL, threading.Event(), 1)["ok"])

    def test_interval_wait_cancel_and_closed_handle(self):
        transport = PymobiledeviceTransport(FakeRunner(), sample_interval_s=2)
        handle = transport.create_capture(CaptureRequest("one", SERIAL, APP))
        self.assertIsNotNone(handle.read_batch(threading.Event(), 1))
        stop = threading.Event(); stop.set()
        self.assertIsNone(handle.read_batch(stop, 1))
        handle.close(); handle.close()
        with self.assertRaises(TransportError):
            handle.read_batch(threading.Event(), 1)

    def test_lookup_scope_and_missing_target_never_produce_filled_zero(self):
        class BrokenRunner(FakeRunner):
            def run(self, *args):
                result = super().run(*args)
                result["data"].pop("lookup_options", None)
                return result
        transport = PymobiledeviceTransport(BrokenRunner(), sample_interval_s=0)
        self.assertEqual(transport.preflight(SERIAL, APP, threading.Event(), 1)["code"], "protocol_error")
        self.assertEqual(transport.apps(SERIAL, threading.Event(), 1)["code"], "protocol_error")

    def test_failed_session_does_not_poison_next_call(self):
        factories = iter([lambda: FakeSDK(paired=False), FakeSDK, FakeSDK])
        runner = FakeRunner(lambda: next(factories)())
        adapter = IOSAdapter(PymobiledeviceTransport(runner, sample_interval_s=0))
        with self.assertRaises(CaptureFailure):
            adapter.collect(CaptureRequest("failure", SERIAL, APP, max_batches=1),
                            lambda e: {"accepted": True}, threading.Event())
        result = adapter.collect(CaptureRequest("retry-new-session", SERIAL, APP, max_batches=1),
                                 lambda e: {"accepted": True}, threading.Event())
        self.assertEqual(result["sample_count"], 1)


class WorkerIPCTests(unittest.TestCase):
    def runner(self):
        return BoundedWorkerRunner(command=[sys.executable, str(ROOT / "tests/fake_pmd_worker.py")], execution="synthetic")

    def test_success_bounded_fake_worker(self):
        result = self.runner().run("apps", SERIAL, None, threading.Event(), 2)
        self.assertEqual(result["provenance"], "synthetic")

    def test_timeout_and_cancel_reap_own_child(self):
        for cancelled in (False, True):
            stop = threading.Event()
            timer = threading.Timer(.2, stop.set) if cancelled else None
            created = []
            real_popen = subprocess.Popen
            def launch(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                created.append(process)
                return process
            if timer: timer.start()
            try:
                with patch("subprocess.Popen", side_effect=launch), self.assertRaises(TransportError) as ctx:
                    self.runner().run("hang", SERIAL, APP, stop, 2 if cancelled else .2)
                self.assertEqual(ctx.exception.code, "cancelled" if cancelled else "timeout")
                self.assertTrue(created)
                self.assertIsNotNone(created[0].poll())
            finally:
                if timer: timer.cancel()

    def test_stdout_stderr_budget_malformed_exit_and_permissions(self):
        for mode, code in (("flood_stdout", "budget_exceeded"), ("flood_stderr", "budget_exceeded"),
                           ("invalid", "protocol_error"), ("exit", "protocol_error"), ("denied", "permission_denied")):
            with self.subTest(mode=mode), self.assertRaises(TransportError) as ctx:
                self.runner().run(mode, SERIAL, APP, threading.Event(), 2)
            self.assertEqual(ctx.exception.code, code)

    def test_invalid_timeout_and_precancel_never_spawn(self):
        with patch("subprocess.Popen", side_effect=AssertionError("must not start")):
            stop = threading.Event(); stop.set()
            with self.assertRaises(TransportError) as ctx:
                self.runner().run("apps", SERIAL, None, stop, 1)
            self.assertEqual(ctx.exception.code, "cancelled")
            for timeout in (0, 61, float("nan")):
                with self.assertRaises(TransportError):
                    self.runner().run("apps", SERIAL, None, threading.Event(), timeout)

    def test_core_stop_during_worker_is_cancelled_not_failed(self):
        stop = threading.Event()
        delegate = self.runner()
        timers = []
        class Runner:
            execution = "synthetic"
            def run(self, operation, device, app, token, timeout):
                result = delegate.run(operation, device, app, token, timeout)
                if operation == "preflight":
                    timer = threading.Timer(.2, stop.set)
                    timers.append(timer); timer.start()
                return result
        try:
            adapter = IOSAdapter(PymobiledeviceTransport(Runner(), sample_interval_s=0))
            events = []
            summary = adapter.collect(CaptureRequest("worker-cancel", "FAKE-HANG", APP, read_timeout_s=2),
                                      lambda e: events.append(e) or {"accepted": True}, stop)
            self.assertEqual(summary["status"], "cancelled")
            self.assertTrue(summary["terminal_delivered"])
            self.assertEqual(events[-1]["payload"]["status"], "cancelled")
        finally:
            for timer in timers: timer.cancel()
