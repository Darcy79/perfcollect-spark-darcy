import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from capture_outcome import CaptureOutcome, completion_message, invoke_capture


class CaptureOutcomeTests(unittest.TestCase):
    def test_cancelled_with_saved_samples_does_not_claim_no_sampling(self):
        for reason in ('user_stop', 'user_requested'):
            outcome = CaptureOutcome('cancelled', reason, samples=2)
            self.assertIsNone(completion_message(outcome))
            self.assertIn('产物生成失败', completion_message(outcome, {'artifacts': [{'status': 'failed'}]}))

    def test_missing_result_never_becomes_success(self):
        result = invoke_capture(lambda: None)
        self.assertEqual((result.status, result.reason), ('failed', 'missing_outcome'))

    def test_exception_and_system_exit_are_failed_results(self):
        for error in (OSError('offline'), SystemExit(1)):
            def capture():
                raise error
            result = invoke_capture(capture)
            self.assertEqual(result.status, 'failed')
            self.assertEqual(result.error, str(error))

    def test_keyboard_interrupt_is_not_swallowed(self):
        def capture():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            invoke_capture(capture)

    def test_complete_with_zero_samples_is_not_performance_evidence(self):
        result = CaptureOutcome('complete', 'duration_elapsed', samples=0)
        self.assertIn('没有有效采样点', completion_message(result))
        self.assertEqual(result.status, 'complete')

    def test_export_failure_does_not_rewrite_capture_result(self):
        result = CaptureOutcome('complete', 'backend_complete', samples=10)
        exports = {'artifacts': [{'kind': 'html', 'status': 'failed'}]}
        self.assertIn('产物生成失败', completion_message(result, exports))
        self.assertIs(invoke_capture(lambda: result), result)
        self.assertIsNone(completion_message(result, {'artifacts': [{'status': 'skipped'}]}))

    def test_cancelled_result_and_invalid_counts(self):
        result = CaptureOutcome('cancelled', 'before_sampling', samples=0)
        self.assertIn('已取消', completion_message(result))
        for count in (-1, True, 1.5):
            with self.subTest(count=count), self.assertRaises(ValueError):
                CaptureOutcome('complete', 'end', samples=count)
