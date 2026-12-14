"""Compatibility entry point for validation/verify_isolated_stream.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "validation" / "verify_isolated_stream.py"), run_name="__main__")
