"""Resolve built-in platform packages from the public workspace."""
import importlib
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def platform_root(name):
    return PROJECT_ROOT / 'platforms' / name


def load_android_module(name):
    # Existing plugins, tests and the standalone collector use the flat import.
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    short_name = name.rsplit('.', 1)[-1]
    implementation = importlib.import_module('platforms.android.' + short_name)
    sys.modules[name] = implementation
    sys.modules.setdefault(short_name, implementation)
