"""Read-only integration with the actual public receiver, never a local copy."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import CaptureRequest, IOSAdapter
from perfcollectios.synthetic import SyntheticTransport, DEVICE, APP

PUBLIC = Path(os.environ.get("PERFCOLLECT_PLATFORM_SOURCE", str(ROOT.parents[1])))
RECEIVER = PUBLIC / "collector" / "platform_capture.py"


@unittest.skipUnless(RECEIVER.is_file(), "Set PERFCOLLECT_PLATFORM_SOURCE to public checkout for integration")
class ReceiverTests(unittest.TestCase):
    def setUp(self):
        # Compile the actual source in memory; do not create __pycache__ in the public checkout.
        self.module = types.ModuleType("actual_platform_capture")
        exec(compile(RECEIVER.read_bytes(), str(RECEIVER), "exec"), self.module.__dict__)

    def events(self):
        events = []
        transport = SyntheticTransport(ROOT / "fixtures/synthetic/normal.json", clock=lambda: (100, "2026-10-17T00:00:00+00:00"))
        IOSAdapter(transport).collect(CaptureRequest("platform-session", DEVICE, APP),
                                      lambda e: events.append(e) or {"accepted": True}, threading.Event())
        return events

    def test_actual_receiver_accepts_complete_missing_value_and_exact_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "platform-session", "ios", execution="synthetic")
            events = self.events()
            try:
                for event in events:
                    self.assertFalse(receiver.emit(event)["duplicate"])
                    self.assertTrue(receiver.emit(copy.deepcopy(event))["duplicate"])
                self.assertEqual(receiver.count, 5)
                self.assertTrue(receiver.ended)
                self.assertEqual(receiver.end_status, "complete")
            finally:
                receiver.close()
            stored = list(self.module.read_events(Path(tmp) / "capture.jsonl"))
            self.assertEqual(stored[1:], events)

    def test_actual_receiver_rejects_conflicts_reused_batch_and_time_regression(self):
        events = self.events()
        for failure in ("same_seq_changed", "new_seq_same_batch", "regressed_time"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "platform-session", "ios", execution="synthetic")
                try:
                    for event in events[:3]: receiver.emit(event)
                    bad = copy.deepcopy(events[2] if failure != "regressed_time" else events[3])
                    if failure == "same_seq_changed":
                        bad["payload"]["host_received_monotonic_ns"] += 1
                    elif failure == "new_seq_same_batch":
                        bad["event_seq"] = 3
                    else:
                        bad["payload"]["samples"][0]["source_timestamp"]["value"] = -1
                    with self.assertRaises(ValueError): receiver.emit(bad)
                    self.assertEqual(receiver.count, 3)
                    self.assertEqual(receiver.seq, 3)
                finally:
                    receiver.close()

    def test_direct_collect_uses_durable_receiver_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "platform-session", "ios", execution="synthetic")
            try:
                result = IOSAdapter(SyntheticTransport(ROOT / "fixtures/synthetic/normal.json")).collect(
                    CaptureRequest("platform-session", DEVICE, APP), receiver.emit, threading.Event())
                self.assertTrue(result["terminal_delivered"])
                self.assertEqual(result["sample_count"], receiver.count)
                self.assertEqual(receiver.end_status, "complete")
            finally:
                receiver.close()

    def test_portable_fixture_manifest_against_actual_receiver(self):
        manifest = json.loads((ROOT / "fixtures/synthetic/manifest.json").read_text(encoding="utf-8"))
        for case in manifest["cases"]:
            with self.subTest(file=case["file"]), tempfile.TemporaryDirectory() as tmp:
                receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", manifest["session_id"], "ios", execution="synthetic")
                error = None
                try:
                    for line in (ROOT / "fixtures/synthetic" / case["file"]).read_text(encoding="utf-8").splitlines():
                        try:
                            receiver.emit(json.loads(line))
                        except ValueError as exc:
                            error = str(exc)
                            break
                    self.assertEqual(receiver.count, case["expected_samples"])
                    self.assertEqual(receiver.end_status, case["expected_status"])
                    if case["expected_error_contains"]:
                        self.assertIn(case["expected_error_contains"], error)
                    else:
                        self.assertIsNone(error)
                finally:
                    receiver.close()

    def test_sdk_fake_client_transport_with_actual_receiver(self):
        from test_pmd_transport import FakeRunner, SERIAL, APP
        from perfcollectios.pmd_transport import PymobiledeviceTransport
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "sdk-fake-session", "ios", execution="synthetic")
            try:
                adapter = IOSAdapter(PymobiledeviceTransport(FakeRunner(), sample_interval_s=0))
                summary = adapter.collect(CaptureRequest("sdk-fake-session", SERIAL, APP, max_batches=2),
                                          receiver.emit, threading.Event())
                self.assertEqual(summary["sample_count"], 2)
                self.assertEqual(receiver.count, 2)
                self.assertEqual(receiver.end_status, "complete")
            finally:
                receiver.close()

    def test_sysmon_realtime_replays_and_exact_event_retry(self):
        root = ROOT / "fixtures/synthetic/sysmon"
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        for case in manifest["cases"]:
            with self.subTest(case=case["file"]), tempfile.TemporaryDirectory() as tmp:
                receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", manifest["session_id"], "ios", execution="synthetic")
                try:
                    for line in (root / case["file"]).read_text(encoding="utf-8").splitlines():
                        event = json.loads(line)
                        self.assertFalse(receiver.emit(event)["duplicate"])
                        self.assertTrue(receiver.emit(copy.deepcopy(event))["duplicate"])
                    self.assertEqual(receiver.count, case["expected_samples"])
                    self.assertEqual(receiver.end_status, case["expected_status"])
                finally:
                    receiver.close()

    def test_production_dvt_worker_factory_with_actual_receiver_synthetic(self):
        from test_production_dvt import ProductionWorkerTests
        from fake_dvt_sdk import SERIAL, APP
        from perfcollectios.sysmon_footprint import SysmonFootprintTransport
        helper = ProductionWorkerTests()
        factory = helper.factory()
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "production-offline", "ios", execution="synthetic")
            try:
                summary = IOSAdapter(SysmonFootprintTransport(factory, interval_ms=100, batch_size=2)).collect(
                    CaptureRequest("production-offline", SERIAL, APP, max_batches=2), receiver.emit, threading.Event())
                self.assertEqual(summary["sample_count"], 4)
                self.assertEqual(receiver.count, 4)
                self.assertEqual(receiver.end_status, "complete")
            finally:
                receiver.close()

    def test_ios26_versioned_rsd_worker_with_actual_receiver(self):
        from test_rsd_production import VersionedWorkerTests
        from fake_dvt_sdk import SERIAL, APP
        from perfcollectios.production import VersionedDvtProviderFactory
        from perfcollectios.sysmon_footprint import SysmonFootprintTransport
        helper = VersionedWorkerTests()
        factory = VersionedDvtProviderFactory(interval_ms=100, batch_size=2, execution="synthetic", runner_factory=helper.runner)
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.BatchReceiver(Path(tmp) / "capture.jsonl", "ios26-offline", "ios", execution="synthetic")
            try:
                summary = IOSAdapter(SysmonFootprintTransport(factory, interval_ms=100, batch_size=2)).collect(
                    CaptureRequest("ios26-offline", SERIAL, APP, max_batches=1), receiver.emit, threading.Event())
                self.assertEqual(summary["sample_count"], 2)
                self.assertEqual(receiver.end_status, "complete")
            finally: receiver.close()
