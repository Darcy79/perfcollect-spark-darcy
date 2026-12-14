"""Compatibility entry point for benchmarks/probe_diagnostics_overhead.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "benchmarks" / "probe_diagnostics_overhead.py"), run_name="__main__")
