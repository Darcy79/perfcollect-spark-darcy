"""Compatibility entry point for diagnostics/list_ios_fps_candidates.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "diagnostics" / "list_ios_fps_candidates.py"), run_name="__main__")
