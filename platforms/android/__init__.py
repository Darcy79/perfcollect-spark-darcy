"""Android implementations for the shared collector."""
from pathlib import Path
import sys

_PLATFORM_ROOT = Path(__file__).resolve().parent
__path__ = [str(_PLATFORM_ROOT / "src" / "perfcollectandroid")]

# Public services and legacy ADB modules still use flat imports. Resolve them
# from this workspace, including when callers import the Android package first.
_collector = str(Path(__file__).resolve().parents[2] / 'collector')
if _collector not in sys.path:
    sys.path.insert(0, _collector)
