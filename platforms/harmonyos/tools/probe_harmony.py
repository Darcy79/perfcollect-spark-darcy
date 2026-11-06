"""Repository-local entry point for the HarmonyOS read-only probe."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from perfcollectharmony.probe import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())

