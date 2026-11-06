import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import CaptureRequest, IOSAdapter, CaptureFailure
from perfcollectios.synthetic import DEVICE, APP
from test_core import HarnessTransport

PUBLIC = Path(os.environ.get("PERFCOLLECT_PLATFORM_SOURCE", str(ROOT.parents[1])))


class InteractiveTests(unittest.TestCase):
    def test_interactive_reserves_events_and_stays_bounded(self):
        self.assertEqual(CaptureRequest("old-default", DEVICE, APP).max_batches, 100)
        self.assertEqual(CaptureRequest.interactive("interactive", DEVICE, APP).max_batches, 99996)
        self.assertEqual(CaptureRequest.interactive("small", DEVICE, APP, event_budget=7).max_batches, 3)
        self.assertEqual(CaptureRequest.interactive("larger", DEVICE, APP, event_budget=1000000).max_batches, 100000)
        for kwargs in ({"event_budget":4}, {"event_budget":True}, {"event_budget":10.0},
                       {"event_budget":7,"max_batches":4}, {"max_batches":True}):
            with self.assertRaises(ValueError): CaptureRequest.interactive("invalid", DEVICE, APP, **kwargs)

    def test_termination_trigger_distinguishes_limit_exhaustion_and_emit_failure(self):
        for limit, trigger in ((1, "batch_limit"), (100, "source_exhausted")):
            events = []
            summary = IOSAdapter(HarnessTransport()).collect(CaptureRequest("trigger", DEVICE, APP, max_batches=limit),
                      lambda e: events.append(e) or {"accepted":True}, threading.Event())
            self.assertEqual(summary["termination_trigger"], trigger)
            self.assertEqual(events[-1]["payload"]["termination_trigger"], trigger)
        with self.assertRaises(CaptureFailure) as ctx:
            IOSAdapter(HarnessTransport()).collect(CaptureRequest("broken", DEVICE, APP), lambda e: None, threading.Event())
        self.assertEqual(ctx.exception.summary["termination_trigger"], "error")

    @unittest.skipUnless((PUBLIC / "collector/ios_backend.py").is_file(), "Public checkout unavailable")
    def test_actual_public_bridge_worker_receiver_live_and_history(self):
        spec = importlib.util.spec_from_file_location("offline_workbench_check", ROOT / "tools/verify_workbench_offline.py")
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix="workbench-test-", dir=ROOT / "docs-local") as directory:
            report = module.run(PUBLIC, Path(directory) / "case")
            self.assertTrue(report["successful"])
            self.assertEqual(len(report["cases"]), 8)
            self.assertTrue(all(c["history_exact_roundtrip"] for c in report["cases"]))
            self.assertEqual(report["cases"][0]["live_time_unit"], "ns")


if __name__ == "__main__": unittest.main()
