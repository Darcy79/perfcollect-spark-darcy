"""Repeat offline checks and retain reviewable records under docs-local only."""
from datetime import datetime
import hashlib
import argparse
import io
import json
import os
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.environment import inventory
from perfcollectios.core import VERSION


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--record-prefix", default="test-results-first-probe-20261021")
    args = parser.parse_args()
    if Path(args.record_prefix).name != args.record_prefix or not args.record_prefix:
        parser.error("record-prefix must be a filename stem")
    stream = io.StringIO()
    started = time.monotonic()
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    public = Path(os.environ.get("PERFCOLLECT_PLATFORM_SOURCE", str(ROOT.parents[1])))
    sources = {}
    for relative in ("collector/platform_capture.py", "collector/perfcollect/adapters/ios/ios_backend.py", "collector/perfcollect/capture/platform_live.py", "collector/perfcollect/workbench/web.py", "collector/perfcollect/capture/platform_capture_policy.py",
                     "collector/perfcollect/adapters/platform_workspace.py", "collector/perfcollect/adapters/workspace_platforms.py",
                     "collector/perfcollect/adapters/builtin_platforms.py", "tests/integration/test_platform_isolation.py"):
        path = public / relative
        sources[relative] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    # Windows may not ship the IANA database. Fixed UTC+08:00 is valid for this report date.
    from datetime import timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    report = {"timestamp": now.isoformat(), "timezone": "Asia/Shanghai", "stage": "ios26_sysmon_workbench_offline",
              "adapter_version": VERSION,
              "chip_power_scope": "closed by user instruction; no direct ordinary-debug counter evidence; no implementation or derived proxy",
              "execution": "synthetic", "real_device_support": False, "device_commands_executed": False,
              "tests_run": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
              "skipped": len(result.skipped), "successful": result.wasSuccessful(),
              "elapsed_s": round(time.monotonic() - started, 3), "inventory": inventory(),
              "public_source_root": str(public), "public_sources_sha256": sources,
              "source_sha256": {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                                for p in sorted((ROOT / "src/perfcollectios").iterdir()) if p.suffix in (".py", ".json")},
              "sdk_code_executed": bool(getattr(sys.modules.get("test_runtime_check"), "SDK_IMPORT_EXECUTED", False)),
              "sdk_execution_scope": "optional SDK import selftest, actual pinned reader/channel/TapService over in-memory frames, source-extracted SDK functions, recorded control/system replay; no new device calls; all target process measurements synthetic",
              "native_sdk_fixtures": "actual SDK decoder fixtures use synthetic process rows and observed controls/system packets; CPU stream tests additionally replay saved genuine iOS26 PID1189 target rows offline with synthetic execution labels",
              "device_control_fixture_sha256": {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                                                for p in sorted((ROOT/"fixtures/device_observed").glob("*.json"))},
              "sdk_source_contract_record": "sdk-production-contract-20261019.json",
              "rsd_source_contract_record": "sdk-rsd-contract-20261019.json", "primary_device_target": "iOS26 USB; not device tested",
              "portable_fixture_cases": json.loads((ROOT / "fixtures/synthetic/manifest.json").read_text(encoding="utf-8")),
              "sysmon_replay_cases": json.loads((ROOT / "fixtures/synthetic/sysmon/manifest.json").read_text(encoding="utf-8")),
              "fixture_sha256": {str(p.relative_to(ROOT / "fixtures/synthetic")): hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in sorted((ROOT / "fixtures/synthetic").rglob("*.json*"))},
              "limits": {"real_cancel_bound_s": "unknown", "remote_cleanup": "unknown",
                         "web_lifecycle_tested": False, "public_full_suite_tested": False}}
    output = ROOT / "docs-local"
    output.mkdir(exist_ok=True)
    (output / (args.record_prefix + ".json")).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / (args.record_prefix + ".txt")).write_text(stream.getvalue(), encoding="utf-8")
    print(stream.getvalue(), end="")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
