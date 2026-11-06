"""Offline checks for capture UI ownership and Android context replacement."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from android_web_bridge import create_android_ui
from android_web_services import attach_android_services
from web import WebServer


class AndroidWebBridgeTests(unittest.TestCase):
    def test_shared_workspace_is_reused_and_close_does_not_stop_server(self):
        server = Mock(port=18880)
        adb = object()
        with patch('web.WebServer') as constructor:
            ui = create_android_ui(SimpleNamespace(port=0), 'unused', adb, 'game', server)
        constructor.assert_not_called()
        server.start.assert_not_called()
        self.assertIs(server.attach_device_services.call_args.kwargs['context'], adb)
        ui.close_workspace()
        server.preparation.closed.set.assert_called_once()
        server.stop.assert_not_called()
        ui.set_status(phase='running')
        server.set_status.assert_called_with(phase='running')
        self.assertTrue(server.set_status.call_args_list[0].kwargs['target_capabilities']['hot_switch'])
        ui.add_sample({'cpu': 1})
        server.add_sample.assert_called_once_with({'cpu': 1})

    def test_standalone_opens_bound_port_and_owns_stop(self):
        server = Mock(port=0)
        server.start.return_value = 18881
        with patch('web.WebServer', return_value=server) as constructor, \
             patch('web.open_browser_when_ready') as browser:
            ui = create_android_ui(SimpleNamespace(port=0), 'unused', None, '')
            ui.open_browser()
        constructor.assert_called_once_with(port=0, output_dir='unused')
        server.start.assert_called_once()
        browser.assert_called_once_with(18881)
        ui.close_workspace()
        server.preparation.closed.set.assert_not_called()
        ui.stop()
        server.stop.assert_called_once()

    def test_replacing_android_context_invalidates_old_probe_and_label_work(self):
        with tempfile.TemporaryDirectory() as folder:
            server = WebServer(port=0, output_dir=folder)
            old = attach_android_services(server, None)
            old_abort = old.apps._abort_label
            old_generation = server._target_generation
            old.apps._resolving = True
            adb = object()
            services = attach_android_services(server, adb, 'new-target')
            self.assertTrue(old_abort.is_set())
            self.assertFalse(services.apps._abort_label.is_set())
            self.assertIs(server.device_context, adb)
            self.assertEqual(server.process_pattern, 'new-target')
            self.assertGreater(server._target_generation, old_generation)
            self.assertFalse(services.apps._resolving)
