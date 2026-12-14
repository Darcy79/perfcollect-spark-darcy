"""Compatibility entry point for research/analyze_activity_frame_evidence.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "research" / "analyze_activity_frame_evidence.py"), run_name="__main__")
