import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from android_web_services import attach_android_services
from web import WebServer


class WebServiceBindingTests(unittest.TestCase):
    def test_rebinding_during_selection_rejects_old_request(self):
        old, new, abort = Mock(), Mock(), Mock()
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder)
            context = object()
            web.attach_device_services(context=context, targets=old,
                                       applications=lambda force: {}, abort=abort)
            def select(snapshot, token):
                self.assertIs(snapshot[0], context)
                web.attach_device_services(context=object(), targets=new,
                                           applications=lambda force: {}, abort=lambda: None)
                return {'name': 'old-device-target'}, None
            old.select.side_effect = select
            self.assertFalse(web.request_start('opaque')[0])
            self.assertIsNone(web.take_start_request())
            new.select.assert_not_called()
            abort.assert_called_once()
            old.invalidate.assert_called_once()

    def test_fresh_offline_and_direct_workspace_do_not_load_android_queries(self):
        code = '''
import sys, tempfile
from web import WebServer
with tempfile.TemporaryDirectory() as folder:
    web = WebServer(output_dir=folder, process_pattern='')
    web.abort_label_resolve()
    assert not web.list_device_apps()['ok']
    web.platform_apps = lambda force: {'ok': True, 'apps': []}
    assert web.list_device_apps()['ok']
    web.set_pending_target('bundle.name', '')
    assert web.request_start()[0]
    assert web.device_context is None
    for name in ('android_queries', 'android_targets', 'android_applications', 'android_web_services'):
        assert name not in sys.modules, name
'''
        result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1] / 'collector',
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_android_binding_is_explicit_and_queries_are_adapter_owned(self):
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder)
            self.assertIsNone(web.device_context)
            first = attach_android_services(web, None)
            self.assertIs(web.target_queries, first.targets)
            self.assertIs(first.apps.queries_provider(), first.queries)
            self.assertEqual(web.platform_apps, first.apps.list_device_apps)

    def test_injected_target_policy_does_not_create_android_services(self):
        policy = Mock()
        policy.select.return_value = ({'name': 'bundle'}, None)
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder, target_queries=policy)
            self.assertTrue(web.request_start('opaque')[0])
            self.assertIsNone(web.device_context)

    def test_detach_cancels_old_tasks_preserves_report_and_allows_fresh_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder)
            old = attach_android_services(web, Mock(serial='OLD'))
            abort = old.apps._abort_label
            web.set_status(report_name='android/run/evidence.jsonl')
            web.detach_device_services()
            self.assertTrue(abort.is_set())
            self.assertIsNone(web.device_context)
            self.assertEqual(web.status['report_name'], 'android/run/evidence.jsonl')
            # Even a retired task asking for its query dependency cannot rebind Web.
            self.assertIs(old.apps.queries_provider(), old.queries)
            self.assertIsNone(web.device_context)
            self.assertIsNot(attach_android_services(web, None), old)

    def test_android_to_harmony_direct_selection_does_not_reuse_old_queries(self):
        from workspace import Preparation
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder)
            old = attach_android_services(web, Mock(serial='OLD'), queries=Mock())
            prep = Preparation(web, manager_factory=lambda: Mock(), harmony_factory=lambda: Mock())
            self.assertTrue(prep.set_platform('harmonyos')[0])
            web.set_pending_target('bundle.name', '')
            self.assertTrue(web.request_start()[0])
            self.assertIsNone(web.device_context)
            self.assertTrue(old.apps._abort_label.is_set())
