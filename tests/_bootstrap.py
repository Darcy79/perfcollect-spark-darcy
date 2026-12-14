"""Share import roots for unittest discovery and targeted module runs."""
from pathlib import Path
import sys

TESTS = Path(__file__).resolve().parent
for directory in (TESTS.parent, TESTS, TESTS.parent / 'collector'):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
