"""Retired standalone workbench entry; use the shared PerfCollect workbench."""
from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    print('[RETIRED] Standalone Harmony workbench entry is disabled. Use the shared PerfCollect workbench.',
          file=sys.stderr)
    print('Harmony library APIs and diagnostic CLIs (probe_harmony.py, capture_app_labels.py, '
          'inspect_app_labels.py) remain available.', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
