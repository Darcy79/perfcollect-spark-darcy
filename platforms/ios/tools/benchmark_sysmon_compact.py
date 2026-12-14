"""Compatibility entry point for benchmarks/benchmark_sysmon_compact.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "benchmarks" / "benchmark_sysmon_compact.py"), run_name="__main__")
