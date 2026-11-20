"""Offline lifecycle and transport checks for the recording help prewarm."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult


HELP = 'SP_daemon --help'


def reply(key='DEVICE_A'):
    return CommandResult(('test-hdc', '-t', key, 'shell', HELP), 0,
                         '-PID process\n-N count\n-c CPU\n-r memory\n-f fps\n',
                         'original stderr', received_host_monotonic_ns=123)


class AppHelpSessionTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(executable='test-hdc')
        self.adapter = HarmonyAdapter(self.client)
        self.session = self.adapter.open_app_help_session('DEVICE_A')
        self.addCleanup(self.session.close)

    def test_prewarm_and_concurrent_start_share_one_query_and_return_raw_response(self):
        entered, release = Event(), Event()
        expected = reply()

        def shell(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release help query')
            return expected

        self.client.shell.side_effect = shell
        self.session.start()
        self.assertTrue(entered.wait(5))
        with ThreadPoolExecutor(max_workers=3) as workers:
            try:
                pending = [workers.submit(self.session.get, 'DEVICE_A') for _ in range(3)]
                self.session.start()
                self.client.shell.assert_called_once_with('DEVICE_A', HELP, timeout_s=10)
            finally:
                release.set()
            for future in pending:
                self.assertIs(expected, future.result(timeout=5))
        self.assertIs(expected, self.session.get('DEVICE_A'))
        self.client.shell.assert_called_once_with('DEVICE_A', HELP, timeout_s=10)

    def test_failed_inflight_warmup_gets_one_shared_fresh_query(self):
        entered, release = Event(), Event()
        expected = reply()

        def shell(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release warmup')
                return replace(expected, output_complete=False, output_limited=True)
            return expected

        self.client.shell.side_effect = shell
        self.session.start()
        self.assertTrue(entered.wait(5))
        with ThreadPoolExecutor(max_workers=3) as workers:
            pending = [workers.submit(self.session.get, 'DEVICE_A') for _ in range(3)]
            release.set()
            for future in pending:
                self.assertIs(expected, future.result(timeout=5))
        self.assertEqual(2, self.client.shell.call_count)

    def test_get_without_start_retries_on_next_call_after_invalid_result(self):
        expected = reply()
        self.client.shell.side_effect = [reply('DEVICE_B'), replace(expected, stdout='invalid'), expected]
        with self.assertRaisesRegex(ValueError, 'different command or device'):
            self.session.get('DEVICE_A')
        with self.assertRaisesRegex(ValueError, 'candidate flags absent'):
            self.session.get('DEVICE_A')
        self.assertIs(expected, self.session.get('DEVICE_A'))
        self.assertEqual(3, self.client.shell.call_count)

    def test_close_wakes_waiters_and_late_result_cannot_cross_sessions(self):
        entered, release = Event(), Event()
        old = reply()
        new = reply('DEVICE_B')

        def shell(key, *args, **kwargs):
            if key == 'DEVICE_A':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release old connection')
                return old
            return new

        self.client.shell.side_effect = shell
        self.session.start()
        self.assertTrue(entered.wait(5))
        with ThreadPoolExecutor(max_workers=1) as workers:
            try:
                waiting = workers.submit(self.session.get, 'DEVICE_A')
                with self.assertRaisesRegex(ValueError, 'different device'):
                    self.session.get('DEVICE_B')
                self.session.close()
                with self.assertRaisesRegex(RuntimeError, 'closed'):
                    waiting.result(timeout=2)
                next_session = self.adapter.open_app_help_session('DEVICE_B')
                self.addCleanup(next_session.close)
                self.assertIs(new, next_session.get('DEVICE_B'))
            finally:
                release.set()
        with self.assertRaisesRegex(RuntimeError, 'closed'):
            self.session.start()
        self.assertIs(new, next_session.get('DEVICE_B'))
        self.assertEqual(2, self.client.shell.call_count)

    def test_expiry_and_same_device_reconnect_make_fresh_queries(self):
        one = reply()
        two = replace(one, received_host_monotonic_ns=124)
        three = replace(one, received_host_monotonic_ns=125)
        self.client.shell.side_effect = [one, two, three]
        with patch('perfcollectharmony.app_help.time') as clock:
            clock.monotonic.return_value = 100
            self.assertIs(one, self.session.get('DEVICE_A'))
            clock.monotonic.return_value = 401
            self.assertIs(two, self.session.get('DEVICE_A'))
            self.session.close()
            reconnected = self.adapter.open_app_help_session('DEVICE_A')
            self.addCleanup(reconnected.close)
            self.assertIs(three, reconnected.get('DEVICE_A'))
        self.assertEqual(3, self.client.shell.call_count)


if __name__ == '__main__':
    unittest.main()
