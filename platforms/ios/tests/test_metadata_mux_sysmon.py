"""All socket readers, SDK clients and sysmon records here are synthetic."""
import asyncio
import copy
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.mux_budget import read_packet, install_mux_budget, MAX_MUX_PACKET_BYTES
from perfcollectios.pmd_api import perform_operation
from perfcollectios.pmd_transport import PymobiledeviceTransport, BoundedWorkerRunner
from perfcollectios.projection import app_info, device_info
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from perfcollectios.sysmon_replay import SysmonReplayFactory
from perfcollectios.transport import TransportError
from test_pmd_transport import FakeSDK, FakeRunner, SERIAL, APP, APPS

FIXTURES = ROOT / "fixtures/synthetic/sysmon"


class MuxBudgetTests(unittest.TestCase):
    def test_oversize_declared_length_never_requests_payload(self):
        for size in (MAX_MUX_PACKET_BYTES + 1, 0xffffffff):
            reads = []
            async def receive(sock, count):
                reads.append(count)
                return struct.pack("<I", size)
            with self.assertRaises(TransportError) as ctx:
                asyncio.run(read_packet(None, receive))
            self.assertEqual(ctx.exception.code, "budget_exceeded")
            self.assertEqual(reads, [4])

    def test_exact_boundary_minimum_invalid_and_short_packets(self):
        async def valid(sock, count):
            return struct.pack("<I", MAX_MUX_PACKET_BYTES) if count == 4 else b"x" * count
        self.assertEqual(len(asyncio.run(read_packet(None, valid))), MAX_MUX_PACKET_BYTES)
        async def empty(sock, count): return struct.pack("<I", 4) if count else b""
        self.assertEqual(asyncio.run(read_packet(None, empty)), struct.pack("<I", 4))
        for header in (b"", b"abc", struct.pack("<I", 3)):
            async def bad(sock, count): return header
            with self.assertRaises(TransportError): asyncio.run(read_packet(None, bad))

    def test_installed_hook_rejects_without_invoking_original(self):
        class FakeMux:
            @staticmethod
            async def _recv_exactly(sock, count): return struct.pack("<I", 0xffffffff)
            @staticmethod
            async def _recv_packet(sock): raise AssertionError("original must not run")
        install_mux_budget(FakeMux)
        with self.assertRaises(TransportError): asyncio.run(FakeMux._recv_packet(None))


class MetadataTests(unittest.TestCase):
    def test_unicode_fallback_and_language_not_inferred(self):
        for native, expected, source in (({"CFBundleDisplayName": "迷你世界🚀"}, "迷你世界🚀", "CFBundleDisplayName"),
                                         ({"CFBundleDisplayName": "  ", "CFBundleName": "游戏"}, "游戏", "CFBundleName"),
                                         ({"CFBundleDisplayName": None, "CFBundleName": ""}, APP, "bundle_identifier"),
                                         ({}, APP, "bundle_identifier")):
            row = app_info(APP, native, "synthetic")
            self.assertEqual((row["label"], row["label_source"]), (expected, source))
            self.assertEqual(row["label_language"], "unknown")
            self.assertEqual(json.loads(json.dumps(row, ensure_ascii=False))["label"], expected)

    def test_device_minimal_fields_and_missing_reasons(self):
        row = device_info(SERIAL, {"ProductType": "iPhone-fixture", "ProductVersion": None, "BuildVersion": 123}, "USB")
        self.assertEqual(row["contract_version"], "ios-device-info-v1")
        self.assertEqual(row["model"], "iPhone-fixture")
        self.assertIsNone(row["os_version"])
        self.assertEqual(row["fields"]["os_version"]["reason"], "field_not_returned_or_empty")
        self.assertEqual(row["fields"]["os_build"]["reason"], "unexpected_field_type")

    def test_big_list_cache_hit_mutation_force_ttl_and_invalidation(self):
        apps = {f"invalid.fake.{i}": {"CFBundleIdentifier": f"invalid.fake.{i}", "CFBundleDisplayName": f"中文应用{i}🚀"}
                for i in range(2000)}
        runner = FakeRunner(lambda: FakeSDK(apps=apps))
        transport = PymobiledeviceTransport(runner)
        started = time.perf_counter()
        first = transport.apps(SERIAL, threading.Event(), 2)
        second = transport.apps(SERIAL, threading.Event(), 2)
        self.assertLess(time.perf_counter() - started, 5, "Synthetic 2000-app projection/cache exceeded loose regression budget")
        self.assertTrue(second["cache"]["hit"])
        self.assertEqual(len(first["apps"]), 2000)
        self.assertEqual(len(runner.instances), 1)
        second["apps"][0]["label"] = "caller mutation"
        self.assertNotEqual(transport.apps(SERIAL, threading.Event(), 2)["apps"][0]["label"], "caller mutation")
        transport.apps(SERIAL, threading.Event(), 2, force=True)
        self.assertEqual(len(runner.instances), 2)
        transport.invalidate_apps(SERIAL)
        transport.apps(SERIAL, threading.Event(), 2)
        self.assertEqual(len(runner.instances), 3)
        transport._apps_cache[SERIAL] = (time.monotonic() - 5, first, 100)
        self.assertFalse(transport.apps(SERIAL, threading.Event(), 2)["cache"]["hit"])
        stop = threading.Event(); stop.set()
        self.assertEqual(transport.apps(SERIAL, stop, 2)["code"], "cancelled")

    def test_oversized_projection_is_rejected_not_truncated_or_cached(self):
        apps = {f"invalid.fake.{i}": {"CFBundleIdentifier": f"invalid.fake.{i}", "CFBundleDisplayName": "名" * 1000} for i in range(1500)}
        transport = PymobiledeviceTransport(FakeRunner(lambda: FakeSDK(apps=apps)))
        result = transport.apps(SERIAL, threading.Event(), 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "budget_exceeded")
        self.assertFalse(transport._apps_cache)


class NetworkTests(unittest.TestCase):
    def test_explicit_network_discovery_identity_apps_and_no_usb_fallback(self):
        sdk = FakeSDK()
        sdk.client.service.mux_device.connection_type = "Network"
        def call(op):
            return asyncio.run(perform_operation({"operation": op, "device_id": SERIAL, "app_id": APP,
                                                 "connection_type": "Network"}, sdk))
        devices = call("discover")["devices"]
        self.assertEqual([d["transport"] for d in devices], ["network"])
        result = call("apps")
        self.assertEqual(result["device"]["transport"], "network")
        self.assertIn(("connect", {"serial": SERIAL, "connection_type": "Network", "autopair": False, "pair_timeout": 0}), sdk.calls)
        sdk.client.service.mux_device.connection_type = "USB"
        with self.assertRaises(TransportError): call("apps")
        self.assertIn("unavailable", PymobiledeviceTransport(connection_type="Network").describe()["wireless_performance"])

    def test_network_worker_failure_boundaries_remain_explicit(self):
        runner = BoundedWorkerRunner(command=[sys.executable, str(ROOT / "tests/fake_pmd_worker.py")],
                                     execution="synthetic", connection_type="Network")
        for operation, code in (("hang", "timeout"), ("exit", "protocol_error"), ("denied", "permission_denied")):
            with self.assertRaises(TransportError) as ctx:
                runner.run(operation, SERIAL, APP, threading.Event(), .3 if operation == "hang" else 2)
            self.assertEqual(ctx.exception.code, code)

    def test_network_transport_discovery_apps_preflight_and_cancel(self):
        class NetworkRunner(FakeRunner):
            connection_type = "Network"
            def run(self, operation, device, app, stop, timeout):
                if stop.is_set(): raise TransportError("cancelled", "synthetic stop")
                sdk = FakeSDK()
                sdk.client.udid = device or SERIAL
                sdk.client.service.mux_device.connection_type = "Network"
                self.instances.append(sdk)
                data = asyncio.run(perform_operation({"operation": operation, "device_id": device, "app_id": app,
                                                       "connection_type": "Network"}, sdk))
                return {"ok": True, "data": data, "provenance": "synthetic", "source_version": sdk.source_version}
        transport = PymobiledeviceTransport(NetworkRunner(), connection_type="Network", sample_interval_s=0)
        self.assertTrue(transport.discover(threading.Event(), 1)["ok"])
        self.assertTrue(transport.apps(SERIAL, threading.Event(), 1)["ok"])
        self.assertTrue(transport.preflight(SERIAL, APP, threading.Event(), 1)["ok"])
        stop = threading.Event(); stop.set()
        self.assertEqual(transport.apps(SERIAL, stop, 1)["code"], "cancelled")


class SysmonTests(unittest.TestCase):
    def collect(self, path, *, hz=1, size=1):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        events = []
        adapter = IOSAdapter(SysmonFootprintTransport(SysmonReplayFactory(path), interval_ms=1000 // hz, batch_size=size))
        summary = adapter.collect(CaptureRequest("test-sysmon", fixture["device_id"], fixture["app_id"]),
                                  lambda e: events.append(e) or {"accepted": True}, threading.Event())
        return summary, events

    def test_production_provider_stays_blocked_and_withdrawn_power_is_not_advertised(self):
        transport = SysmonFootprintTransport()
        self.assertEqual(transport.preflight("d", "app", threading.Event(), 1)["code"], "service_unavailable")
        self.assertFalse(transport.describe()["real_device_support"])
        self.assertNotIn("power", transport.describe())
        self.assertNotIn("power", IOSAdapter().describe())
        self.assertNotIn("power", PymobiledeviceTransport().describe())
        self.assertIsNone(transport.describe()["sampling"]["highest_declared_real_hz"])

    def test_native_attribute_decode_keeps_byte_value_pid_raw_time_unknown(self):
        summary, events = self.collect(FIXTURES / "10hz_burst10.input.json", hz=10, size=10)
        self.assertEqual(summary["sample_count"], 10)
        batch = events[2]["payload"]
        metric = batch["samples"][0]["metrics"]["memory.phys_footprint_bytes"]
        self.assertEqual((metric["value"], metric["unit"], metric["scope"]), (1048576, "bytes", "process"))
        self.assertEqual(metric["semantic_status"], "synthetic_only")
        self.assertEqual(batch["samples"][0]["target"]["process_id"], 42)
        self.assertEqual(batch["batch_timing"]["first_observation_to_delivery_ns"], 905000000)
        self.assertIsNone(metric["sampling"]["effective_interval_ns"])
        self.assertIn("native_envelope_text", json.loads(batch["raw_evidence"]["text"]))

    def test_default_four_ten_hz_and_batch_send_delay_preserved(self):
        for name, hz, size, count, delay in (("default_1hz", 1, 1, 3, 5000000), ("1hz_batch10", 1, 10, 10, 9005000000),
                                           ("4hz_batches", 4, 4, 10, 755000000), ("10hz_burst10", 10, 10, 10, 905000000)):
            with self.subTest(name=name):
                summary, events = self.collect(FIXTURES / (name + ".input.json"), hz=hz, size=size)
                self.assertEqual(summary["sample_count"], count)
                batch = next(e["payload"] for e in events if e["event"] == "sample_batch")
                self.assertEqual(batch["batch_timing"]["first_observation_to_delivery_ns"], delay)
                self.assertEqual(batch["samples"][0]["metrics"]["memory.phys_footprint_bytes"]["sampling"]["requested_interval_ns"], 1000000000 // hz)

    def test_missing_footprint_invalid_values_schema_identity_and_unordered(self):
        original = json.loads((FIXTURES / "10hz_burst10.input.json").read_text(encoding="utf-8"))
        for mode in ("missing", "negative", "formatted", "bool", "schema", "identity", "time"):
            fixture = copy.deepcopy(original)
            observation = fixture["packets"][0]["observations"][1]
            values = observation["row"]["Processes"]["42"]
            if mode == "missing": values[-1] = None
            elif mode == "negative": values[-1] = -1
            elif mode == "formatted": values[-1] = "1MB"
            elif mode == "bool": values[-1] = True
            elif mode == "schema": values.pop()
            elif mode == "identity": values[1] = "restarted-instance"
            elif mode == "time": observation["host_observed_monotonic_ns"] = 0
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "synthetic.json"
                path.write_text(json.dumps(fixture), encoding="utf-8")
                if mode == "missing":
                    _, events = self.collect(path, hz=10, size=10)
                    metric = events[2]["payload"]["samples"][1]["metrics"]["memory.phys_footprint_bytes"]
                    self.assertIsNone(metric["value"])
                    self.assertEqual(metric["quality"], "missing")
                else:
                    with self.assertRaises(CaptureFailure): self.collect(path, hz=10, size=10)

    def test_gap_cancel_disconnect_and_repeat_isolation(self):
        _, events = self.collect(FIXTURES / "host_gap.input.json", hz=4, size=4)
        self.assertTrue(events[3]["payload"]["samples"][0]["sequence"]["host_receipt_gap"])
        summary, _ = self.collect(FIXTURES / "cancelled.input.json", hz=10, size=10)
        self.assertEqual((summary["status"], summary["sample_count"]), ("cancelled", 10))
        with self.assertRaises(CaptureFailure) as ctx: self.collect(FIXTURES / "disconnected.input.json", hz=4, size=4)
        self.assertEqual((ctx.exception.summary["code"], ctx.exception.summary["sample_count"]), ("device_unavailable", 4))
        for _ in range(2): self.assertEqual(self.collect(FIXTURES / "default_1hz.input.json")[0]["sample_count"], 3)

    def test_mixed_probe_scheduling_does_not_repeat_slow_values_on_fast_ticks(self):
        events = [json.loads(s) for s in (FIXTURES / "mixed_10hz_1hz.events.jsonl").read_text(encoding="utf-8").splitlines()]
        metrics = [s["metrics"]["synthetic.slow_probe"] for e in events if e["event"] == "sample_batch" for s in e["payload"]["samples"]]
        self.assertEqual(len(metrics), 20)
        self.assertEqual(sum(m["value"] is not None for m in metrics), 2)
        self.assertTrue(all(m["reason"] for m in metrics if m["value"] is None))
