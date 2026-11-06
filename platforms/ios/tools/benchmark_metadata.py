"""Offline synthetic name-list/cache benchmark. No real SDK or phone calls."""
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import threading
import time
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from perfcollectios.pmd_transport import PymobiledeviceTransport
from test_pmd_transport import FakeRunner, FakeSDK, SERIAL


def main():
    native = {f"invalid.benchmark.{i}": {"CFBundleIdentifier": f"invalid.benchmark.{i}", "CFBundleDisplayName": f"中文应用🚀{i}"} for i in range(2000)}
    runner = FakeRunner(lambda: FakeSDK(apps=native))
    transport = PymobiledeviceTransport(runner, apps_cache_ttl_s=30)
    stop = threading.Event()
    tracemalloc.start()
    before = time.perf_counter()
    first = transport.apps(SERIAL, stop, 5)
    miss = time.perf_counter() - before
    times = []
    for _ in range(10):
        before = time.perf_counter()
        reply = transport.apps(SERIAL, stop, 5)
        times.append(time.perf_counter() - before)
        assert reply["cache"]["hit"] and len(reply["apps"]) == 2000
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    report = {"provenance": "synthetic", "sdk_or_device_calls": False, "host": platform.platform(),
              "python": platform.python_version(), "entries": 2000, "cache_hits": 10,
              "fake_sdk_queries": len(runner.instances), "cold_projection_s": round(miss, 6),
              "cached_median_s": round(statistics.median(times), 6), "cached_max_s": round(max(times), 6),
              "tracemalloc_peak_bytes": peak, "encoded_cache_bytes": sum(e[2] for e in transport._apps_cache.values()),
              "budget_scope": "Cache byte budget is serialized size, not a whole-process RAM ceiling",
              "all_entries_preserved": len(first["apps"]) == 2000,
              "projection_source_sha256": hashlib.sha256((ROOT / "src/perfcollectios/projection.py").read_bytes()).hexdigest()}
    path = ROOT / "docs-local/metadata-benchmark-20261017.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
