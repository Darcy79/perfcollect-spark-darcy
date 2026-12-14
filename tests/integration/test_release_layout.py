"""Exercise shipped files without the source checkout, user caches or PYTHONPATH."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from perfcollect.reports import report_zip
from perfcollect.workbench.dashboard_assets import dashboard_asset, dashboard_script
from platform_paths import COLLECTOR_DIR, PROJECT_ROOT
from tools.make_zip import collect


class ReleaseLayoutTests(unittest.TestCase):
    def test_distribution_imports_from_an_unrelated_working_directory(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "工作台 release"
            for source, name in collect():
                parts = set(Path(name).parts)
                self.assertFalse({"tests", "output", "docs-local", "fixtures", ".venv-ios",
                                  "dev_environment.py", "ios_history_replay.py", "raw-window.bin"} & parts, name)
                self.assertFalse(Path(name).as_posix().startswith("tools/checks/"), name)
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            program = """
import importlib, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'collector'))
import desktop, main, history_service, platform_capture, export_report, web
from perfcollect.workbench import web as actual_web
from perfcollect.adapters.ios.ios_backend import verify_sources
from perfcollect.adapters.harmonyos.harmony_backend import HarmonyBackend
from platform_paths import COLLECTOR_DIR, platform_root
assert COLLECTOR_DIR == root / 'collector'
assert web is actual_web and Path(web.WEB_DIR) == root / 'web'
assert (COLLECTOR_DIR / 'ios_continuous_worker.py').is_file()
verify_sources(platform_root('ios'))
assert (platform_root('harmonyos') / 'src/perfcollectharmony/__init__.py').is_file()
for shim in COLLECTOR_DIR.glob('android_*.py'):
    module = importlib.import_module(shim.stem)
    assert module is importlib.import_module('platforms.android.' + shim.stem)
    assert Path(module.__file__).resolve().is_relative_to(platform_root('android') / 'src')
from platforms.android.connection.adb import _WINDOWS_TOOL_MANIFEST
assert _WINDOWS_TOOL_MANIFEST.is_file()
"""
            subprocess.run([sys.executable, "-I", "-B", "-c", program, str(root)],
                           cwd=scratch, timeout=30, check=True)
            probes = root / "platforms/android/probes"
            for metric, filename in (("cpu", "build-manifest.json"), ("fps", "fps-build-manifest.json")):
                manifest = json.loads((probes / "bin" / filename).read_bytes())
                source = probes / "src" / f"perfcollect_{metric}_probe.c"
                self.assertEqual(manifest["source"], source.name)
                # Manifests hash LF source text; binaries must match byte for byte.
                normalized = source.read_bytes().replace(b"\r\n", b"\n")
                self.assertEqual(sha256(normalized).hexdigest(), manifest["source_sha256"])
                for abi in ("arm64-v8a", "armeabi-v7a"):
                    name = f"perfcollect_{metric}_{abi}.elf"
                    data = (probes / "bin" / name).read_bytes()
                    self.assertEqual(manifest["artifacts"][name],
                                     {"bytes": len(data), "sha256": sha256(data).hexdigest()})

    def test_zip_parallel_entry_points_survive_package_moves(self):
        with patch.object(sys, "_base_executable", "pythonw.exe", create=True), \
                patch.object(report_zip.os, "cpu_count", return_value=2):
            for filename, expected in (("main.py", True), ("history_service.py", True),
                                       ("desktop.py", False), ("perfcollect/reports/main.py", False)):
                with self.subTest(filename=filename), patch.object(
                        sys.modules["__main__"], "__file__", str(COLLECTOR_DIR / filename), create=True):
                    self.assertEqual(report_zip._can_spawn(), expected)

    def test_public_asset_paths_remain_flat_and_manifest_is_bounded(self):
        assets = PROJECT_ROOT / "web" / "assets"
        self.assertTrue(dashboard_script(assets))
        for name in ("app.js", "style.css", "report.js", "report_actions.js", "echarts.min.js"):
            self.assertTrue(dashboard_asset(assets, name).is_file(), name)
        for name in ("../app.js", "history/report.js", "unknown.js", "vendor\\echarts.min.js"):
            with self.assertRaises(ValueError):
                dashboard_asset(assets, name)
        with tempfile.TemporaryDirectory() as scratch:
            (Path(scratch) / "dashboard_scripts.json").write_text('["../app.js"]', encoding="utf8")
            with self.assertRaises(ValueError):
                dashboard_script(scratch)
