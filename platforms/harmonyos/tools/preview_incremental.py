"""Compatibility entry point for tools/research/preview_incremental.py."""
from importlib import import_module
from pathlib import Path
import sys

root = str(Path(__file__).resolve().parents[1])
if root not in sys.path:
    sys.path.insert(0, root)
implementation = import_module('tools.research.preview_incremental')

if __name__ == '__main__':
    raise SystemExit(implementation.main())
sys.modules[__name__] = implementation
