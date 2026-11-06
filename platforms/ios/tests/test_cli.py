import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "run_ios.py"), *args], cwd=ROOT,
                              text=True, encoding="utf-8", capture_output=True, timeout=5)

    def test_describe_inventory_and_default_discover(self):
        described = self.cli("describe")
        self.assertEqual(described.returncode, 0, described.stderr)
        self.assertFalse(json.loads(described.stdout)["real_device_support"])
        inventory = self.cli("inventory")
        self.assertEqual(inventory.returncode, 0, inventory.stderr)
        self.assertIn("no device queries", json.loads(inventory.stdout)["device_state"])
        discovered = self.cli("discover")
        self.assertEqual(json.loads(discovered.stdout)["devices"], [])
        self.assertEqual(json.loads(discovered.stdout)["code"], "tool_unavailable")

    def test_demo_requires_explicit_synthetic_and_session(self):
        self.assertNotEqual(self.cli("demo").returncode, 0)
        self.assertNotEqual(self.cli("demo", "--session-id", "x").returncode, 0)

    def test_demo_uses_core_and_stdout_admission(self):
        result = self.cli("demo", "--session-id", "cli-platform-session", "--synthetic-fixture",
                          str(ROOT / "fixtures/synthetic/normal.json"))
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(events[0]["session_id"], "cli-platform-session")
        self.assertEqual(events[-1]["payload"]["sample_count"], 5)
        self.assertEqual(events[-1]["payload"]["execution"], "synthetic")
