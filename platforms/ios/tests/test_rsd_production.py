"""Only synthetic USB/RSD/tunnel facades; no real socket, SDK or phone calls."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import IOSAdapter, CaptureRequest
from perfcollectios.dvt_api import perform_dvt_operation
from perfcollectios.production import Dvt16ProviderFactory, VersionedDvtProviderFactory, create_production_transport
from perfcollectios.rsd_route import version_route, validate_rsd, OwnedUsbRsd, load_owned_rsd
from perfcollectios.rsd_budget import install_rsd_budget, install_rsd_close
from perfcollectios.dtx_budget import BudgetState, MAX_MESSAGE
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.transport import TransportError
from fake_dvt_sdk import FakeRsdSDK, SERIAL, APP
from test_production_dvt import request


class VersionRoutingTests(unittest.TestCase):
    def test_unreviewed_userspace_dependency_fails_without_sdk_or_fallback(self):
        for version in ("0.3.6", "0.4.0", "1.0.0"):
            with patch("importlib.metadata.version", return_value=version), patch("perfcollectios.sdk_contract.verify_sources", side_effect=AssertionError("must not load SDK")):
                with self.assertRaises(TransportError) as ctx: load_owned_rsd(None, BudgetState())
                self.assertEqual(ctx.exception.code, "unsupported_version")

    def test_explicit_version_groups_not_unbounded_major_comparison(self):
        for version, route in (("16.7.10", "windows_usb_ios16"), ("17.4", "windows_usb_rsd_coredevice"),
                               ("17.0", "windows_usb_rsd_tunneld"), ("17.3.1", "windows_usb_rsd_tunneld"),
                               ("17.7.2", "windows_usb_rsd_coredevice"), ("18.0", "windows_usb_rsd_coredevice"),
                               ("18.2", "windows_usb_rsd_coredevice"), ("26.0", "windows_usb_rsd_coredevice"),
                               ("26.1", "windows_usb_rsd_coredevice"), ("26.5", "windows_usb_rsd_coredevice"),
                               ("27.0", "windows_usb_rsd_coredevice"), ("27.3.1", "windows_usb_rsd_coredevice")):
            self.assertEqual(version_route({"DeviceClass": "iPhone", "ProductVersion": version})["route"], route)
        for version in ("19.0", "25.0", "28.0", "27.0 beta", "26.0 beta", None):
            with self.assertRaises(TransportError): version_route({"DeviceClass": "iPhone", "ProductVersion": version})
        for version in ("17.3.1", "27.0"):
            values = {"DeviceClass": "iPhone", "ProductVersion": version}
            self.assertEqual(version_route(values)["support_status"], "experimental_device_unverified")
            with self.assertRaises(TransportError): version_route(values, connection_type="Network")
        with self.assertRaises(TransportError): version_route({"DeviceClass": "iPhone", "ProductVersion": "26.0"}, "ios16")

    def test_experimental_ipad_and_ios15_are_usb_only_and_excluded_from_restricted_factory(self):
        versioned = VersionedDvtProviderFactory().describe()
        self.assertEqual(versioned["code_gate"]["device_class"], "iPhone or iPad (experimental USB)")
        self.assertEqual(versioned["version_matrix"]["15.x"], "experimental_usb_legacy_dvt")
        self.assertEqual(versioned["code_gate"]["connection_type"], "USB")
        self.assertIn("Developer Mode already enabled on iOS/iPadOS 16 and later; not applicable on 15.x",
                      versioned["requirements"])
        self.assertIn("15.x", versioned["experimental_ipad_usb_versions"])
        restricted = Dvt16ProviderFactory().describe()
        self.assertEqual(restricted["code_gate"]["device_class"], "iPhone")
        self.assertEqual(restricted["code_gate"]["ios"], "16.x only")
        self.assertIn("Developer Mode already enabled", restricted["requirements"])
        for device, version, route in (
            ("iPhone", "15.7.10", "windows_usb_ios15"),
            ("iPad", "15.7", "windows_usb_ios15"),
            ("iPad", "16.7", "windows_usb_ios16"),
            ("iPad", "17.3.1", "windows_usb_rsd_tunneld"),
            *(("iPad", version, "windows_usb_rsd_coredevice") for version in ("17.4", "18.2", "26.0", "27.0")),
        ):
            values = {"DeviceClass": device, "ProductVersion": version}
            with self.subTest(device=device, version=version):
                self.assertEqual(version_route(values)["route"], route)
                self.assertEqual(version_route(values)["support_status"], "experimental_device_unverified")
                with self.assertRaises(TransportError):
                    version_route(values, "ios16")
                with self.assertRaises(TransportError):
                    version_route(values, connection_type="Network")
        for device, version in (("iPod", "15.7"), ("iPad", "19.0"), ("iPad", "15.7 beta"), ("iPad", "015.7")):
            with self.assertRaises(TransportError):
                version_route({"DeviceClass": device, "ProductVersion": version})

    def test_ios26_end_to_end_api_identity_byte_schema_and_close_order(self):
        sdk = FakeRsdSDK()
        result = asyncio.run(perform_dvt_operation(request(route_policy="auto"), sdk))
        envelope = result["envelope"]
        self.assertEqual(envelope["readiness"]["route"], "windows_usb_rsd_coredevice")
        self.assertEqual(envelope["readiness"]["device"]["os_version"], "26.0")
        self.assertTrue(envelope["readiness"]["rsd"]["identity_verified"])
        self.assertEqual(envelope["observations"][0]["row"]["Processes"][42][1], 1048576)
        self.assertLess(sdk.calls.index("dvt_close"), sdk.calls.index("owned_rsd_close"))
        self.assertLess(sdk.calls.index("owned_rsd_close"), sdk.calls.index("lockdown_close"))

    def test_missing_identity_version_service_partial_init_cleanup(self):
        for failure, code in (("identity", "device_unavailable"), ("build", "device_unavailable"),
                              ("service", "service_unavailable"), ("close", "cleanup_failed")):
            sdk = FakeRsdSDK(rsd_fail=failure)
            with self.subTest(failure=failure), self.assertRaises(TransportError) as ctx:
                asyncio.run(perform_dvt_operation(request(route_policy="auto"), sdk))
            self.assertEqual(ctx.exception.code, code)
            self.assertIn("owned_rsd_close", sdk.calls)
            self.assertEqual(sdk.calls[-1], "lockdown_close")
        sdk = FakeRsdSDK(rsd_fail="open")
        with self.assertRaises(RuntimeError): asyncio.run(perform_dvt_operation(request(route_policy="auto"), sdk))
        self.assertIn("owned_rsd_close", sdk.calls)
        self.assertNotIn("tap_start", sdk.calls)


class OwnershipTests(unittest.TestCase):
    def make(self, *, fail=False, foreign=False, connection_type="USB", service_route=None, service_serial=SERIAL):
        calls = []
        class Service:
            mux_device = SimpleNamespace(serial=service_serial, connection_type=service_route or connection_type)
            async def close(self): calls.append("proxy_service_close")
        class Client:
            udid = SERIAL
            async def start_lockdown_service(self, name): calls.append(("start_service", name)); return Service()
        class Proxy:
            SERVICE_NAME = "com.apple.internal.devicecompute.CoreDeviceProxy"
            def __init__(self, service, identifier): calls.append(("proxy", identifier))
        async def original(*args): raise AssertionError("SDK implicit selector/fallback must not run")
        module = SimpleNamespace(_active_tunnel=object() if foreign else None, _create_no_root_tunnel_provider=original)
        class Tunnel:
            def __init__(self, **kwargs): self.args = kwargs; calls.append(("tunnel_args", kwargs))
            async def aopen(self):
                await module._create_no_root_tunnel_provider(self.args["serial"], self.args["autopair"], self.args["remotepairing_fallback"])
                if fail: raise RuntimeError("synthetic RSD setup failed")
                return "synthetic-rsd"
            async def aclose(self): calls.append("owned_tunnel_close")
        module.UserspaceRsdTunnel = Tunnel
        return OwnedUsbRsd(Client(), module, Proxy, connection_type=connection_type), module, calls, original

    def test_existing_user_owner_never_adopted_or_closed(self):
        owner, module, calls, original = self.make(foreign=True)
        foreign = module._active_tunnel
        async def exercise():
            with self.assertRaises(TransportError): await owner.aopen()
            await owner.aclose()
        asyncio.run(exercise())
        self.assertFalse(calls)
        self.assertIs(module._active_tunnel, foreign)
        self.assertIs(module._create_no_root_tunnel_provider, original)

    def test_exact_usb_selector_false_pairing_fallback_and_owned_close(self):
        for fail in (False, True):
            owner, module, calls, original = self.make(fail=fail)
            async def exercise():
                if fail:
                    with self.assertRaises(RuntimeError): await owner.aopen()
                else: self.assertEqual(await owner.aopen(), "synthetic-rsd")
                await owner.aclose(); await owner.aclose()
            asyncio.run(exercise())
            args = next(c[1] for c in calls if isinstance(c, tuple) and c[0] == "tunnel_args")
            self.assertEqual(args, {"serial": SERIAL, "autopair": False, "remotepairing_fallback": False})
            self.assertEqual(calls.count("owned_tunnel_close"), 1)
            self.assertIs(module._create_no_root_tunnel_provider, original)

    def test_network_requires_exact_mux_service_before_creating_proxy(self):
        for service_route, service_serial in (("Network", SERIAL), ("USB", SERIAL), ("Network", "OTHER")):
            with self.subTest(service_route=service_route, service_serial=service_serial):
                owner, module, calls, original = self.make(connection_type="Network",
                    service_route=service_route, service_serial=service_serial)
                expected = service_route == "Network" and service_serial == SERIAL

                async def exercise():
                    if expected:
                        self.assertEqual(await owner.aopen(), "synthetic-rsd")
                    else:
                        with self.assertRaises(TransportError) as ctx:
                            await owner.aopen()
                        self.assertEqual(ctx.exception.code, "device_unavailable")
                    await owner.aclose()

                asyncio.run(exercise())
                self.assertIn(("start_service", "com.apple.internal.devicecompute.CoreDeviceProxy"), calls)
                self.assertIn(("tunnel_args", {"serial": SERIAL, "autopair": False,
                                              "remotepairing_fallback": False}), calls)
                self.assertEqual(("proxy", SERIAL) in calls, expected)
                self.assertEqual(calls.count("proxy_service_close"), 1)
                self.assertIs(module._create_no_root_tunnel_provider, original)

    def test_constructor_failure_restores_selector_and_rsd_close_attempts_both_components(self):
        owner, module, calls, original = self.make()
        class BadTunnel:
            def __init__(self, **kwargs): raise RuntimeError("synthetic constructor failure")
        module.UserspaceRsdTunnel = BadTunnel
        async def exercise():
            with self.assertRaises(RuntimeError): await owner.aopen()
        asyncio.run(exercise())
        self.assertIs(module._create_no_root_tunnel_provider, original)
        closed = []
        class FailedLockdown:
            async def close(self): closed.append("lockdown"); raise RuntimeError("synthetic failure")
        class Service:
            async def close(self): closed.append("xpc")
        class Rsd:
            lockdown, service = FailedLockdown(), Service()
        install_rsd_close(Rsd)
        with self.assertRaises(TransportError): asyncio.run(Rsd().close())
        self.assertEqual(closed, ["lockdown", "xpc"])


class RsdBudgetTests(unittest.TestCase):
    def bindings(self, *, size=0, stream_id=1):
        class Frame:
            @staticmethod
            def parse_frame_header(raw): return SimpleNamespace(stream_id=stream_id, parse_body=lambda data: None), size
        class Xpc:
            def __init__(self): self.reads = []; self._buffered_data_frames = []; self._previous_frame_data = b""
            async def _recvall(self, n): self.reads.append(n); return b"x" * n
            async def _receive_frame(self): raise AssertionError("original frame reader must not run")
            async def _receive_next_data_frame(self): return SimpleNamespace(data=b"x" * 10)
        class Plane:
            async def _handle(self, reader, writer): pass
        class Tcp:
            async def request_tunnel_establish(self): return {"clientParameters": {"mtu": 1280}, "serverRSDPort": 123}
        return SimpleNamespace(UserspaceDialPlane=Plane), SimpleNamespace(Frame=Frame, FRAME_HEADER_SIZE=9, RemoteXPCConnection=Xpc), SimpleNamespace(RemotePairingTcpTunnel=Tcp)

    def test_oversize_http2_frame_and_file_stream_rejected_before_body(self):
        for size, stream in ((MAX_MESSAGE + 1, 1), (1, 4)):
            user, remote, tunnel = self.bindings(size=size, stream_id=stream)
            install_rsd_budget(user, remote, tunnel, BudgetState())
            connection = remote.RemoteXPCConnection()
            with self.assertRaises(TransportError): asyncio.run(connection._receive_frame())
            self.assertEqual(connection.reads, [9])

    def test_rsd_accumulation_and_tunnel_handshake_bounds(self):
        user, remote, tunnel = self.bindings()
        install_rsd_budget(user, remote, tunnel, BudgetState())
        connection = remote.RemoteXPCConnection(); connection._previous_frame_data = b"x" * MAX_MESSAGE
        with self.assertRaises(TransportError): asyncio.run(connection._receive_next_data_frame())
        self.assertEqual(asyncio.run(tunnel.RemotePairingTcpTunnel().request_tunnel_establish())["serverRSDPort"], 123)

    def test_bad_mtu_and_relay_connection_budget(self):
        user, remote, tunnel = self.bindings()
        async def bad(tun): return {"clientParameters": {"mtu": 0xffffffff}, "serverRSDPort": 123}
        tunnel.RemotePairingTcpTunnel.request_tunnel_establish = bad
        install_rsd_budget(user, remote, tunnel, BudgetState())
        with self.assertRaises(TransportError): asyncio.run(tunnel.RemotePairingTcpTunnel().request_tunnel_establish())
        async def exercise():
            user, remote, tunnel = self.bindings()
            release, entered = asyncio.Event(), []
            async def hold(plane, reader, writer):
                entered.append(True)
                await release.wait()
            user.UserspaceDialPlane._handle = hold
            install_rsd_budget(user, remote, tunnel, BudgetState())
            plane = user.UserspaceDialPlane()
            tasks = [asyncio.create_task(plane._handle(None, SimpleNamespace(close=lambda: None))) for _ in range(16)]
            await asyncio.sleep(0)
            closed = []
            try:
                with self.assertRaises(TransportError): await plane._handle(None, SimpleNamespace(close=lambda: closed.append(True)))
                self.assertEqual(len(entered), 16)
                self.assertTrue(closed)
            finally:
                release.set()
                await asyncio.gather(*tasks)
        asyncio.run(exercise())


class VersionedWorkerTests(unittest.TestCase):
    def runner(self, mode="ios26", marker=None):
        command = [sys.executable, str(ROOT / "tests/fake_dvt_worker.py"), mode]
        if marker: command.append(str(marker))
        return BoundedWorkerRunner(command=command, execution="synthetic", request_options={"interval_ms": 100,
            "batch_size": 2, "route_policy": "auto"}, cooperative_cancel=True, cooperative_grace_s=4)

    def test_versioned_factory_ios26_worker_pipeline_and_ios16_compatibility(self):
        for mode in ("ios26", "ios18", "normal"):
            factory = VersionedDvtProviderFactory(interval_ms=100, batch_size=2, execution="synthetic", runner_factory=lambda: self.runner(mode))
            from perfcollectios.sysmon_footprint import SysmonFootprintTransport
            events = []
            result = IOSAdapter(SysmonFootprintTransport(factory, interval_ms=100, batch_size=2)).collect(
                CaptureRequest("versioned-test", SERIAL, APP, max_batches=1), lambda e: events.append(e) or {"accepted": True}, threading.Event())
            self.assertEqual(result["sample_count"], 2)
            self.assertEqual(events[2]["payload"]["raw_evidence"]["provenance"], "synthetic")

    def test_ios26_cooperative_cancel_closes_owned_rsd(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "started"
            stop = threading.Event()
            def cancel():
                end = time.monotonic() + 4
                while not marker.exists() and time.monotonic() < end: time.sleep(.01)
                stop.set()
            thread = threading.Thread(target=cancel); thread.start()
            try:
                with self.assertRaises(TransportError) as ctx:
                    self.runner("ios26hang", marker).run("dvt_sample", SERIAL, APP, stop, 6)
                report = ctx.exception.evidence["worker_cleanup_report"]
                self.assertIn("owned_rsd_close", [c["action"] for c in report["cleanup"]])
                self.assertTrue(all(c["status"] == "local_call_returned" for c in report["cleanup"]))
            finally: thread.join(5)
