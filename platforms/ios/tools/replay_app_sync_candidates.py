"""Compatibility entry point for research/replay_app_sync_candidates.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "research" / "replay_app_sync_candidates.py"), run_name="__main__")
