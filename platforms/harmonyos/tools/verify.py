"""Run the local checks used by Windows CI; no device access or dependencies."""
from __future__ import annotations

import argparse
import compileall
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.check_consistency import check


def test_result_ok(result, *, require_js: bool) -> bool:
    if not result.wasSuccessful():
        return False
    unexpected = [(case, reason) for case, reason in result.skipped if not reason.startswith('local-device-fixture: ')]
    if require_js and unexpected:
        print('[ERROR] Strict verification rejects skipped tests:')
        for test, reason in unexpected:
            print(f'  {test}: {reason}')
        return False
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Compile, test and check metadata without accessing a device')
    parser.add_argument('--require-js', action='store_true', help='Require Node dashboard regressions; only local recording skips are allowed')
    args = parser.parse_args(argv)
    syntax_ok = all([compileall.compile_dir(str(ROOT / directory), quiet=1)
                     for directory in ('src', 'tests', 'tools')])
    if not syntax_ok:
        return 1
    suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'), pattern='test_*.py')
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    tests_ok = test_result_ok(result, require_js=args.require_js)
    errors, summary = check(ROOT)
    for error in errors:
        print('[ERROR] ' + error)
    if not tests_ok or errors:
        return 1
    print(f"[PASS] syntax, {summary['test_count']} tests, metadata; skipped={len(result.skipped)}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
