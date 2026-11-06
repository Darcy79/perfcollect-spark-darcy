import hashlib
import importlib.metadata
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.environment_check import diagnose_environment, _host, _sdk_origin
HAS_PACKAGING = importlib.util.find_spec("packaging") is not None


class EnvironmentTests(unittest.TestCase):
    def fixture(self, folder):
        root = Path(folder)
        source = b"raise AssertionError('SDK must never execute during static check')\n"
        file = root / "pymobiledevice3/module.py"; file.parent.mkdir(); file.write_bytes(source)
        init = file.with_name("__init__.py"); init.write_bytes(source)
        manifest = {"modules":{"pymobiledevice3.module":{"path":"pymobiledevice3/module.py",
                    "bytes":len(source),"sha256":hashlib.sha256(source).hexdigest()}}}
        def dist(version, requires=(), python=">=3.11"):
            return SimpleNamespace(version=version, requires=requires, metadata={"Requires-Python":python},
                                   locate_file=lambda name: root / name)
        table = {"pymobiledevice3":dist("11.32.0", ["dep>=2", "ignored; python_version<'1.0'"]),
                 "pmd-pytcp":dist("0.3.7"), "dep":dist("2.1"), "openpyxl":dist("3.1.5")}
        def lookup(name):
            if name not in table: raise importlib.metadata.PackageNotFoundError(name)
            return table[name]
        host = {**_host(), "system":"Windows", "windows_build":19045, "frozen":False}
        return table, lookup, manifest, host, init, file

    def check(self, fixture, **kwargs):
        table, lookup, manifest, host, init, file = fixture
        with patch("perfcollectios.environment_check.metadata.distribution", side_effect=lookup), \
             patch("perfcollectios.environment_check.metadata.version", return_value="test-packaging"), \
             patch("perfcollectios.environment_check.contract", return_value=manifest), \
             patch("perfcollectios.environment_check._host", return_value=host), \
             patch("perfcollectios.environment_check._sdk_origin", return_value=str(init)):
            return diagnose_environment(**kwargs)

    @unittest.skipUnless(HAS_PACKAGING, "Optional packaging parser unavailable; missing-parser gate is still tested")
    def test_static_success_never_imports_sdk_spawns_or_uses_network(self):
        import builtins
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name.startswith("pymobiledevice3"): raise AssertionError("SDK import forbidden")
            return original(name, *args, **kwargs)
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder)
            with patch("builtins.__import__", side_effect=guarded), \
                 patch("subprocess.Popen", side_effect=AssertionError("No worker")), \
                 patch("socket.socket", side_effect=AssertionError("No network")):
                result = self.check(fixture, additional_requirements=("openpyxl",))
            self.assertTrue(result["static_ready"], result["issues"])
            self.assertFalse(result["sdk_import_tested"])
            self.assertFalse(result["worker_started"])
            self.assertFalse(result["device_commands"])
            self.assertEqual(result["worker"]["command"][0], sys.executable)
            self.assertTrue(all(c["status"] == "matched" for c in result["source_checks"]))

    def test_missing_sdk_and_pytcp_are_explicit_current_interpreter_blockers(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder); fixture[0].clear()
            result = self.check(fixture)
            self.assertFalse(result["ok"])
            missing = {i.get("name") for i in result["issues"] if i["code"] == "required_distribution_missing"}
            self.assertEqual(missing, {"pymobiledevice3","pmd-pytcp"})

    def test_actual_root_spec_lookup_does_not_execute_package_init(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder)
            before = {name for name in sys.modules if name.startswith("pymobiledevice3")}
            with patch.object(sys, "path", [folder, *sys.path]):
                self.assertEqual(Path(_sdk_origin()), fixture[-2])
            self.assertEqual(before, {name for name in sys.modules if name.startswith("pymobiledevice3")})

    def test_source_drift_and_version_mismatch_block(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder)
            fixture[0]["pymobiledevice3"].version = "11.32.1"
            fixture[0]["pmd-pytcp"].version = "0.4.0"
            fixture[-1].write_bytes(b"changed source")
            codes = {i["code"] for i in self.check(fixture)["issues"]}
            self.assertTrue({"sdk_version_mismatch","pytcp_version_mismatch","sdk_source_contract_failed"} <= codes)

    @unittest.skipUnless(HAS_PACKAGING, "Optional packaging parser unavailable")
    def test_transitive_missing_version_python_and_extra_markers(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder); table = fixture[0]
            table["dep"].version = "1.0"
            table["dep"].metadata["Requires-Python"] = "<3.0"
            table["dep"].requires = ["extra_dependency; extra=='fast'"]
            table["pmd-pytcp"].requires = ["dep[fast]", "missing_dependency"]
            result = self.check(fixture)
            codes = {i["code"] for i in result["issues"]}
            self.assertTrue({"dependency_missing","dependency_version_mismatch","dependency_python_mismatch"} <= codes)
            self.assertTrue(any(i.get("name") == "extra_dependency" for i in result["issues"]))
            self.assertFalse(any(i.get("name") == "ignored" for i in result["issues"]))

    def test_unsupported_windows_frozen_and_source_shadow(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder)
            fixture[3].update(windows_build=19044, frozen=True)
            fixture[0]["pymobiledevice3"].locate_file = lambda name: Path(folder) / "wrong" / name
            codes = {i["code"] for i in self.check(fixture)["issues"]}
            self.assertTrue({"unsupported_windows","frozen_worker_unsupported","sdk_import_resolution_mismatch"} <= codes)

    def test_no_packaging_cannot_claim_dependencies_passed(self):
        import builtins
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name.startswith("packaging"): raise ImportError("fixture parser missing")
            return original(name, *args, **kwargs)
        with tempfile.TemporaryDirectory() as folder:
            fixture = self.fixture(folder)
            with patch("builtins.__import__", side_effect=guarded): result = self.check(fixture)
            self.assertFalse(result["ok"])
            self.assertIn("dependency_evaluator_unavailable", {i["code"] for i in result["issues"]})

    def test_malformed_arguments_are_rejected(self):
        for value in ("openpyxl", [""], ["x"]*33):
            with self.assertRaises(ValueError): diagnose_environment(additional_requirements=value)


if __name__ == "__main__": unittest.main()
