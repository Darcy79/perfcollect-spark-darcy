"""Compatibility entry point for validation/generate_sysmon_replays.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "validation" / "generate_sysmon_replays.py"), run_name="__main__")
