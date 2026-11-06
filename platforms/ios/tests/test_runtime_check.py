import importlib.metadata
from pathlib import Path
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.transport import TransportError

try:
    SDK_AVAILABLE = importlib.metadata.version("pymobiledevice3") == "11.32.0"
except importlib.metadata.PackageNotFoundError:
    SDK_AVAILABLE = False
SDK_IMPORT_EXECUTED = False


class RuntimeCheckTests(unittest.TestCase):
    def test_selftest_rejects_device_targets_before_sdk_import(self):
        with self.assertRaises(TransportError) as ctx:
            BoundedWorkerRunner().run("sdk_selftest", "MUST-NOT-CONNECT", None, threading.Event(), 10)
        self.assertEqual(ctx.exception.code, "protocol_error")

    @unittest.skipUnless(SDK_AVAILABLE, "Optional fixed SDK not installed; real import selftest skipped")
    def test_no_device_actual_worker_sdk_import(self):
        global SDK_IMPORT_EXECUTED
        SDK_IMPORT_EXECUTED = True
        result = BoundedWorkerRunner().run("sdk_selftest", None, None, threading.Event(), 30)
        data = result["data"]
        self.assertEqual(data["kind"], "no_device_sdk_import_selftest")
        self.assertEqual(data["interpreter"], sys.executable)
        self.assertFalse(data["device_commands"])
        self.assertFalse(data["tunnel_opened"])
        self.assertEqual(data["static_source_checks"], 24)
        self.assertEqual(data["network_contract"]["verified_modules"],1)
        self.assertEqual(data["graphics_queue_items"], 8)
        self.assertEqual(data["external_or_device_io_attempts"], [])
        self.assertTrue(all(not p["bind_executed"] for p in data["suppressed_local_import_probes"]))


if __name__ == "__main__": unittest.main()
