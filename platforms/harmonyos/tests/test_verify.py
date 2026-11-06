from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.verify import test_result_ok


class VerifyTests(unittest.TestCase):
    def test_strict_mode_rejects_missing_js_even_when_unittest_succeeds(self):
        from contextlib import redirect_stdout
        import io
        result = Mock(skipped=[('dashboard regression', 'Node unavailable')])
        result.wasSuccessful.return_value = True
        with redirect_stdout(io.StringIO()):
            self.assertFalse(test_result_ok(result, require_js=True))
        self.assertTrue(test_result_ok(result, require_js=False))

    def test_failures_fail_and_full_success_passes(self):
        result = Mock(skipped=[])
        result.wasSuccessful.return_value = False
        self.assertFalse(test_result_ok(result, require_js=True))
        result.wasSuccessful.return_value = True
        self.assertTrue(test_result_ok(result, require_js=True))
