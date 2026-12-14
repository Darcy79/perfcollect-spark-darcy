"""Compatibility entry point for validation/verify_sdk_contract.py."""
from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).resolve().parent / "validation" / "verify_sdk_contract.py"), run_name="__main__")
