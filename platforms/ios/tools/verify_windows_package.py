"""Offline wheel build/import/worker check using existing local setuptools only."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.core import VERSION


def main():
    output = ROOT / "docs-local/dist"
    output.mkdir(exist_ok=True)
    # No pip resolution, network, SDK import or installation.
    subprocess.run([sys.executable, "-c", "from setuptools.build_meta import build_wheel; build_wheel('docs-local/dist')"],
                   cwd=ROOT, check=True, capture_output=True)
    wheel = output / ("perfcollectios-" + VERSION + "-py3-none-any.whl")
    with zipfile.ZipFile(wheel) as archive, tempfile.TemporaryDirectory(prefix="ios-wheel-check-") as folder:
        names = archive.namelist()
        required = ["perfcollectios/" + n for n in ("timeouts.py", "pmd_worker.py",
                    "sdk_contract_11_32_0.json", "sdk_contract_rsd_11_32_0.json", "target_capabilities.py", "environment_check.py")]
        assert all(name in names for name in required)
        metadata = archive.read("perfcollectios-" + VERSION + ".dist-info/METADATA").decode()
        assert 'pymobiledevice3==11.32.0' in metadata
        assert 'pmd-pytcp<0.4,>=0.3.7' in metadata
        archive.extractall(folder)
        env = os.environ.copy()
        env["PYTHONPATH"] = folder
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        script = """
import json, sys, threading
from pathlib import Path
from perfcollectios import CaptureRequest, diagnose_environment
from perfcollectios.production import create_production_transport, create_sysmon_observation_transport
from perfcollectios.sdk_contract import contract
from perfcollectios.pmd_transport import BoundedWorkerRunner
assert Path(__import__('perfcollectios').__file__).parent.parent.samefile(Path(sys.argv[1]))
assert create_production_transport().describe()['timeout_policy']['seconds']['preflight'] == 30
assert create_sysmon_observation_transport().describe()['target_policy'] == 'sysmon_observe'
assert CaptureRequest.interactive('budget','serial','bundle').max_batches == 99996
environment = diagnose_environment()
assert environment['worker']['command'][0] == sys.executable
assert not environment['worker_started'] and not environment['device_commands']
assert contract()['sdk_version'] == '11.32.0'
runner = BoundedWorkerRunner(command=[sys.executable, sys.argv[2], 'ios26observe'], execution='synthetic',
    cooperative_cancel=True, request_options={'interval_ms':100,'batch_size':1,'route_policy':'auto','target_policy':'sysmon_observe'})
reply = runner.run('dvt_sample','SYNTHETIC-DVT','invalid.synthetic.dvt',threading.Event(),5)
assert reply['data']['envelope']['observations'][0]['row']['Processes']['42'][1] == 1048576
assert reply['data']['envelope']['readiness']['target_policy'] == 'sysmon_observe'
assert not any(name == 'pymobiledevice3' or name.startswith('pymobiledevice3.') for name in sys.modules)
print(json.dumps({'wheel_import':True,'packaged_worker_fake_sdk':True,'sdk_executed':False}))
"""
        checked = subprocess.run([sys.executable, "-c", script, folder, str(ROOT / "tests/fake_dvt_worker.py")],
                                 cwd=folder, env=env, capture_output=True, text=True)
        if checked.returncode:
            raise RuntimeError(checked.stderr)
    record = {"date": "2026-10-20", "host": sys.platform, "python": sys.version,
              "artifact": str(wheel.relative_to(ROOT)), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
              "required_files": required, "checks": json.loads(checked.stdout),
              "distribution": "Python wheel with source files; not a frozen executable",
              "real_sdk_dependencies_installed_or_imported": False, "device_commands": False}
    record_name = "windows-package-20261020.json" if VERSION == "0.6.0" else "windows-package-" + VERSION + "-20261020.json"
    (ROOT / "docs-local" / record_name).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record["checks"]))


if __name__ == "__main__": main()
