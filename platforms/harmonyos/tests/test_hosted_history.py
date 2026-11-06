from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from build_hosted_fixtures import hosted_case, PACKAGE
from verify_hosted_history import run


class HostedHistoryTests(unittest.TestCase):
    def test_synchronous_sink_ack_and_raw_apps_are_used_in_same_capture(self):
        offered = []; snapshots = []
        def receive(event):
            offered.append(deepcopy(event))
            return {'durable': True, 'duplicate': False}
        events, result = hosted_case(emit_sink=receive, apps_sink=lambda value: snapshots.append(deepcopy(value)), normalize=False)
        self.assertEqual(events, offered)
        self.assertEqual((20, 'complete'), (result['sample_count'], result['terminal_status']))
        snapshot = snapshots[0]
        self.assertTrue(snapshot['evidence']['processes']['output_complete'])
        self.assertIn(PACKAGE, snapshot['evidence']['processes']['stdout'])
        self.assertEqual([123], next(app for app in snapshot['apps'] if app['package'] == PACKAGE)['pids'])
        binding = events[0]['payload']['hosted_target']['host_binding']
        self.assertEqual(snapshot['evidence']['processes']['received_host_monotonic_ns'],
                         binding['snapshot_received_host_monotonic_ns'])

    def test_receiver_refusal_is_not_counted_as_an_acknowledged_batch(self):
        events, result = hosted_case(emit_sink=lambda event: False if event['event'] == 'sample_batch' else None)
        self.assertEqual((0, None, 'RuntimeError'),
                         (result['sample_count'], result['terminal_status'], result['raised']))
        self.assertFalse(any(event['event'] == 'sample_batch' for event in events))
        self.assertIn(result['capture_observation']['cleanup_status'], ('completed', 'completed_no_custom_resources'))

    def test_integration_rejects_output_outside_local_artifact_directory_before_import(self):
        output = ROOT / 'collector/output/hosted-audit-must-not-create'
        with patch('verify_hosted_history.public_modules') as loader:
            with self.assertRaisesRegex(ValueError, 'docs-local'):
                run(ROOT / 'missing-public-source', output)
            loader.assert_not_called()
            self.assertFalse(output.exists())
