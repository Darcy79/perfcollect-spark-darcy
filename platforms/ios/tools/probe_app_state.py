"""Compatibility entry point for diagnostics/probe_app_state.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "diagnostics" / "probe_app_state.py"), run_name="__main__")
