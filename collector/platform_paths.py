"""Resolve built-in platform packages from the public workspace."""
import importlib
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parent.parent
COLLECTOR_DIR = PROJECT_ROOT / "collector"


def platform_root(name):
    return PROJECT_ROOT / 'platforms' / name


def use_backend_source(root, package):
    source = Path(root).resolve() / 'src'
    expected = source / package / '__init__.py'
    if not expected.is_file():
        raise RuntimeError(f"采集后端源码缺失：{expected}")
    if str(source) not in sys.path[:1]:
        sys.path.insert(0, str(source))
    module = importlib.import_module(package)
    origin = getattr(module, '__file__', None)
    if not origin or Path(origin).resolve() != expected:
        raise RuntimeError(f"已加载的 {package} 与配置的源码目录不同，请重启工作台：{source}")


def import_builtin_module(name):
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    return importlib.import_module('platforms.' + name)


def load_android_module(name):
    # Existing plugins, tests and the standalone collector use the flat import.
    short_name = name.rsplit('.', 1)[-1]
    implementation = import_builtin_module('android.' + short_name)
    sys.modules[name] = implementation
    sys.modules.setdefault(short_name, implementation)
