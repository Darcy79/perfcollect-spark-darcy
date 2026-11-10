import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from _dvt_network_path import (MAX_NOTIFICATIONS, NetworkObservation, _instance, prepare_network_monitor,
                               read_network_path)
from probe_dvt_device_info import worker_command


def update(serial, stamp, *, rx=100, tx=10):
    return (2, [0, rx, 0, tx, 0, 0, 0, 0, 0, serial, stamp])


def detect(index, pid, serial):
    return (1, [b'private-address-a', b'private-address-b', index, pid, 0, 0, serial, 0])


class NetworkObservationTests(unittest.TestCase):
    def setUp(self):
        self.obs = NetworkObservation(42)
        self.obs.accepting = True
        self.obs.observe((0, [1, 'en0']))
        self.obs.observe((0, [2, 'pdp_ip0']))
        self.inventory = [{'interface': 'en0', 'reported_kind': 'wifi'},
                          {'interface': 'pdp_ip0', 'reported_kind': 'cellular'}]

    def project(self, *, same=True):
        return self.obs.project(self.inventory, same_instance=same)

    def test_path_requires_reported_kind_and_counter_growth(self):
        self.obs.observe(detect(2, 42, 8))
        self.obs.observe(update(8, 1, rx=100))
        self.assertEqual(self.project()['path'], 'unknown')
        self.obs.observe(update(8, 2, rx=101))
        self.assertEqual(self.project()['path'], 'cellular')
        self.inventory.pop()
        report = self.project()
        self.assertEqual(report['path'], 'unknown')
        self.assertEqual(report['active_interfaces'], [{'interface': 'pdp_ip0', 'reported_kind': 'unknown'}])
        self.assertNotIn('private-address', json.dumps(report))

    def test_both_paths_and_process_reuse(self):
        for index in (1, 2):
            self.obs.observe(detect(index, 42, index))
            self.obs.observe(update(index, 1))
            self.obs.observe(update(index, 2, tx=11))
            self.assertEqual(self.project()['path'], 'wifi' if index == 1 else 'mixed')
        self.assertEqual(self.project(same=False)['path'], 'unknown')
        self.assertEqual(self.project(same=False)['active_interfaces'], [])

    def test_reset_stale_other_pid_and_pre_detection_updates_do_not_count(self):
        self.obs.observe(update(8, 1))
        self.obs.observe(detect(1, 42, 8))
        self.obs.observe(update(8, 2, tx=11))
        self.obs.observe(update(8, 3, rx=90, tx=12))
        self.obs.observe(update(8, 3, rx=1000, tx=1000))
        self.obs.observe(detect(2, 41, 9))
        self.obs.observe(update(9, 3))
        self.obs.observe(update(9, 4, rx=300))
        self.assertEqual(self.project()['reason'], 'no_target_counter_growth')

    def test_conflicting_serial_and_notification_budget_fail_closed(self):
        self.obs.observe(detect(1, 42, 8))
        self.obs.observe(detect(2, 42, 8))
        self.assertEqual(self.project()['reason'], 'conflicting_connection_serial')
        self.obs = NetworkObservation(42)
        self.obs.accepting = True
        for _ in range(MAX_NOTIFICATIONS + 1):
            self.obs.observe((0, [1, 'en0']))
        self.assertEqual(self.project()['reason'], 'notification_budget')
        self.assertEqual(self.project()['notifications'], MAX_NOTIFICATIONS)

    def test_update_without_native_time_is_reported_as_unsupported(self):
        self.obs.observe(detect(1, 42, 8))
        self.obs.observe((2, update(8, 1)[1][:-1]))
        report = self.project()
        self.assertEqual(report['invalid_event_counts']['update'], 1)
        self.assertEqual(report['reason'], 'unsupported_event_fields')


class NetworkMonitorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_start_stop_and_bracketed_process_identity(self):
        calls = []
        budget = SimpleNamespace(wire_bytes=100)

        class DeviceInfo:
            def __init__(self, reused=False):
                self.reused = reused
                self.reads = 0

            async def network_information(self):
                return {'pdp_ip0': 'Cellular'}

            async def running_processes(self):
                self.reads += 1
                return [{'pid': 42, 'name': 'Game', 'startAbsTime': 1001 if self.reused and self.reads == 2 else 1000}]

            @property
            def service(self):
                return self

        def factory(_dvt, obs):
            class Monitor:
                async def connect(self):
                    pass

                async def start_monitoring(self):
                    obs.observe((0, [2, 'pdp_ip0']))
                    obs.observe(detect(2, 42, 9))
                    obs.observe(update(9, 1))
                    obs.observe(update(9, 2, rx=101))
                    budget.wire_bytes += 50

                async def stop_monitoring(self):
                    obs.observe(detect(1, 42, 9))  # Tail is outside the window.
                    budget.wire_bytes += 10
                    if fail_stop:
                        raise TimeoutError

            monitor = Monitor()
            monitor.service = monitor
            return monitor

        async def call(coro, stage, _timeout):
            calls.append(stage)
            return await coro

        for reused, fail_stop in ((False, False), (True, False), (False, True)):
            with self.subTest(reused=reused, fail_stop=fail_stop):
                calls.clear()
                report = {}
                with patch('_dvt_network_path.WINDOW_S', .01):
                    await read_network_path(DeviceInfo(reused), None, factory, SimpleNamespace, budget,
                                            call, 42, 'Game', report)
                expected = ['network_inventory', 'process_before', 'network_channel', 'network_start',
                            'network_window', 'network_stop']
                if not fail_stop:
                    expected.append('process_after')
                self.assertEqual(calls, expected)
                self.assertEqual(report['monitor_cleanup'], 'failed' if fail_stop else 'stopped')
                self.assertEqual(report['monitor_dtx_wire_bytes'], 60)
                self.assertEqual(report['network_path']['path'], 'unknown' if reused or fail_stop else 'cellular')

    async def test_sdk_source_and_handlers_load_without_connecting(self):
        monitor, date_type = prepare_network_monitor()
        wrapped = monitor(object(), NetworkObservation(42))
        channel_cls = type(wrapped)._inferred_service_class
        self.assertEqual(channel_cls.IDENTIFIER, 'com.apple.instruments.server.services.networking')
        self.assertEqual(channel_cls._dtx_notification_handler, '_on_notification')
        self.assertEqual(channel_cls._dtx_dispatch_handler, '_on_dispatch')
        date = date_type(1234.5)
        row = {'pid': 42, 'name': 'Game', 'startDate': date}
        self.assertIsNotNone(_instance([row], 42, 'Game', date_type))
        self.assertIsNone(_instance([row, row], 42, 'Game', date_type))
        self.assertIsNone(_instance([row], 42, 'Other', date_type))

    def test_network_mode_defaults_to_describe_only(self):
        cmd, env = worker_command(['--network-path-pid=42', '--target-name=Game'])
        completed = subprocess.run(cmd, env=env, capture_output=True, check=True, timeout=20)
        report = json.loads(completed.stdout)
        self.assertFalse(report['device_commands'])
        self.assertEqual(report['window_s'], 5)
