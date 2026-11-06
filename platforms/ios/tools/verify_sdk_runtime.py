"""Run the actual bounded worker import selftest. No discovery/connection operation."""
import hashlib
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.environment_check import diagnose_environment
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.transport import TransportError


def main():
    record = {"interpreter":sys.executable, "environment":diagnose_environment(additional_requirements=("openpyxl",)),
              "phone_operations_requested":False}
    try:
        result = BoundedWorkerRunner().run("sdk_selftest", None, None, threading.Event(), 30)
        record.update(successful=True, worker=result)
    except TransportError as exc:
        record.update(successful=False, error={"code":exc.code,"reason":str(exc),"evidence":exc.evidence})
    lock = ROOT / "deployment/requirements-windows-ios-py312.lock"
    record["lock_sha256"] = hashlib.sha256(lock.read_bytes()).hexdigest() if lock.is_file() else None
    (ROOT / "docs-local/sdk-runtime-isolated-20261021.json").write_text(json.dumps(record,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"successful":record["successful"], "interpreter":sys.executable,
                      "error":record.get("error")},ensure_ascii=False))
    return 0 if record["successful"] else 1


if __name__ == "__main__": raise SystemExit(main())
