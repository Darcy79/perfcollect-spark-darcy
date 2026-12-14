"""Compatibility entry point for validation/replay_ios_long_archive.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "validation" / "replay_ios_long_archive.py"), run_name="__main__")
