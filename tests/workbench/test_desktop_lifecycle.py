"""Desktop ownership boundaries; no physical devices or GUI required."""
import io
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from desktop import Desktop
from desktop_runtime import InstanceLock, ServiceProcess, capture_environment, request, watch_parent
from history_service import HistoryLeases, HistoryServer
from perfcollect.workbench.web import WebServer


class DesktopLifecycleTests(unittest.TestCase):
    def test_wireless_setup_is_opt_in_isolated_and_rechecks_the_device(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'PERFCOLLECT_IOS_WIRELESS_PYTHON': ''}):
            host = Desktop(folder, Path(folder))
            capture = host.capture = Mock(port=8001)
            host.window = Mock()
            host.window.get_current_url.return_value = 'http://127.0.0.1:8001/'
            row = dict(serial='usb-A', identity='a', transport='usb', state='device', os_version='15.7')
            prep = dict(platform='ios', devices=[row])
            state = {'phase': 'prepare'}
            responses = {'/api/status': state, '/api/preparation': prep}
            python = Path(folder) / 'wireless.exe'
            with patch('desktop.request', side_effect=lambda port, path, **kw: responses[path]), \
                 patch('perfcollect.adapters.ios.ios_wireless_workspace.wireless_python', return_value=python), \
                 patch.object(host, '_install_ios_runtime') as install:
                self.assertFalse(host.prepare_ios_wireless('usb-A')['ok'])
                row['os_version'] = '26.6.1'
                host.window.get_current_url.return_value = 'http://127.0.0.1:8001/report.html'
                self.assertFalse(host.prepare_ios_wireless('usb-A')['ok'])
                host.window.get_current_url.return_value = 'http://127.0.0.1:8001/'
                self.assertFalse(host.prepare_ios_wireless('other')['ok'])
                state['running'] = True
                self.assertFalse(host.prepare_ios_wireless('usb-A')['ok'])
                state['running'] = False
                install.assert_not_called()
                install.side_effect = lambda *_: row.update(identity='b')
                self.assertFalse(host.prepare_ios_wireless('usb-A')['ok'])
                install.side_effect = lambda *_: None
                self.assertFalse(host.prepare_ios_wireless('usb-A')['ok'])
                install.reset_mock()
                install.side_effect = lambda *_: python.touch()
                self.assertTrue(host.prepare_ios_wireless('usb-A')['ok'])
                self.assertTrue(host.prepare_ios_wireless('usb-A')['ok'])
                install.assert_called_once_with('wireless', Path(folder) / 'ios-wireless-setup.log')
                self.assertIs(host.capture, capture)
                capture.stop.assert_not_called()

    def test_prepare_ios_keeps_workstation_until_checked_service_is_ready(self):
        for success in (False, True):
            with self.subTest(success=success), tempfile.TemporaryDirectory() as folder:
                host = Desktop(folder, Path(folder))
                old = host.capture = Mock(port=8001)
                host.window = Mock()
                host.window.get_current_url.return_value = 'http://127.0.0.1:8001/?desktop=1'
                new = Mock()
                new.wait_ready.return_value = {'port': 8002}
                responses = {'/api/status': {'phase':'prepare'}, '/api/preparation': {
                    'platform':'ios', 'preparation_action':'prepare_ios_usb'},
                    '/api/platform?platform=ios': {'ok':success}}
                with patch('desktop.request', side_effect=lambda port, path, **kw: responses[path]), \
                     patch('desktop.subprocess.run'), patch.dict(os.environ, SystemRoot='C:/Windows'), \
                     patch('desktop.subprocess.CREATE_NO_WINDOW', 0, create=True), \
                     patch('desktop.capture_environment', return_value=('python', {'PERFCOLLECT_IOS_PYTHON':'python'})), \
                     patch.object(host, 'new_capture_service', return_value=new):
                    self.assertEqual(host.prepare_ios_usb()['ok'], success)
                self.assertIs(host.capture, new if success else old)
                (old if success else new).stop.assert_called_once()
                (new if success else old).stop.assert_not_called()

    def test_ios_usb_device_preparation_is_bound_to_current_usb_selection(self):
        row = {'serial':'usb-A', 'state':'device', 'transport':'usb'}
        with tempfile.TemporaryDirectory() as directory:
            host = Desktop(directory, Path(directory))
            host.capture = Mock(port=8001)
            host.window = Mock()
            host.window.get_current_url.return_value = 'http://127.0.0.1:8001/'
            snapshot = {'platform':'ios', 'devices':[row]}
            responses = {'/api/status':{'phase':'prepare'}, '/api/preparation':snapshot}
            environment = {'PERFCOLLECT_IOS_PYTHON':'selected-python'}
            with patch('desktop.request', side_effect=lambda port, path, **kw: responses[path]), \
                 patch('desktop.capture_environment', return_value=('selected-python', environment)), \
                 patch('desktop.subprocess.run') as run:
                run.return_value = Mock(returncode=0, stdout='{"ok":true}')
                self.assertFalse(host.prepare_ios_device('unselected')['ok'])
                run.assert_not_called()
                self.assertTrue(host.prepare_ios_device('usb-A')['ok'])
                args = run.call_args.args[0]
                self.assertEqual(args[0], 'selected-python')
                self.assertEqual(args[args.index('--udid') + 1], 'usb-A')
                run.return_value = Mock(returncode=1, stdout='{"ok":false,"error":"授权已取消"}')
                self.assertEqual(host.prepare_ios_device('usb-A'), {'ok':False,'error':'授权已取消'})

    def test_shutdown_survives_late_capture_callback(self):
        server = WebServer()
        prepare, capture = Mock(), Mock()
        server.set_shutdown_callback(prepare)
        server.request_shutdown()
        server.set_shutdown_callback(capture)
        prepare.assert_called_once_with()
        capture.assert_called_once_with()

    def test_callback_replacement_does_not_stop_a_normal_session(self):
        server = WebServer()
        callback = Mock()
        server.set_shutdown_callback(callback)
        callback.assert_not_called()

    def test_parent_eof_requests_graceful_shutdown(self):
        stopped = threading.Event()
        watch_parent(stopped.set, io.StringIO(''))
        self.assertTrue(stopped.wait(2))

    def test_history_tabs_and_refresh_have_independent_leases(self):
        now = [0]
        leases = HistoryLeases(clock=lambda: now[0])
        leases.update('a'); leases.update('b')
        leases.update('a', closing=True)
        now[0] = 40
        self.assertFalse(leases.expired())
        leases.update('b', closing=True)
        now[0] = 55
        leases.update('b')  # Refresh during the close grace.
        self.assertFalse(leases.expired())
        leases.update('b', closing=True)
        now[0] = 86
        self.assertTrue(leases.expired())

    def test_history_crashed_tab_eventually_releases_service(self):
        now = [0]
        leases = HistoryLeases(clock=lambda: now[0])
        leases.update('a')
        now[0] = 179
        self.assertFalse(leases.expired())
        now[0] = 181
        self.assertTrue(leases.expired())

    def test_history_does_not_expose_capture_controls(self):
        with tempfile.TemporaryDirectory() as folder:
            server = HistoryServer(folder)
            port = server.start()
            try:
                self.assertEqual(request(port, '/api/runs'), [])
                self.assertEqual(request(port, '/api/history-session'), {'managed': True})
                report = Path(folder) / 'ios/20261201_150356/perfcollect_20261201_150356.jsonl'
                report.parent.mkdir(parents=True)
                report.write_text('{"event":"meta","platform":"ios"}\n', encoding='utf-8')
                url = '/api/delete-report?name=' + report.relative_to(folder).as_posix()
                self.assertEqual(request(port, url, data=b''), {'ok': True})
                self.assertFalse(report.parent.exists())
                self.assertEqual(request(port, '/api/runs'), [])
                with self.assertRaises(HTTPError) as error:
                    request(port, '/api/start', data=b'')
                self.assertEqual(error.exception.code, 404)
            finally:
                server.stop()

    def test_instance_lock_is_released_without_stale_pid_kills(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'instance.lock'
            lock = InstanceLock(path)
            try:
                with self.assertRaises(RuntimeError):
                    InstanceLock(path)
            finally:
                lock.close()
            InstanceLock(path).close()

    def test_capture_close_does_not_stop_history(self):
        from perfcollect.workbench.desktop_window import centered_bounds
        self.assertEqual(centered_bounds((0, 0, 1920, 1040), (1280, 860)), (320, 90, 1280, 860))
        self.assertEqual(centered_bounds((-1920, 0, 1920, 1040), (1280, 860)), (-1600, 90, 1280, 860))
        self.assertEqual(centered_bounds((0, 0, 1366, 728), (1280, 860)), (43, 24, 1280, 680))
        startup = Desktop('.', Path('.'))
        startup.capture, startup.window = Mock(), Mock()
        startup.capture.port = 12345
        startup.window.get_current_url.return_value = 'about:blank'
        startup.show_ready_window()
        startup.activate()
        startup.window.show.assert_not_called()
        startup.window.get_current_url.return_value = 'http://127.0.0.1:12345/?desktop=1'
        startup.show_ready_window()
        startup.show_ready_window()
        startup.window.show.assert_called_once_with()
        startup.window.evaluate_js.assert_called_once()
        with patch('desktop.os.name', 'nt'), patch('perfcollect.workbench.desktop_window.bring_to_front') as front:
            startup.on_shown()
            front.assert_called_once_with(startup.window)
            startup.closing = True
            startup.on_shown()
            front.assert_called_once()
            startup.closing = False
        with patch('desktop.ServiceProcess') as process:
            startup.prepare_capture_service()
            process.assert_not_called()  # Reuse the already-started backend.
        for status in ({'running': False, 'phase': 'prepare'},
                       {'running': True, 'phase': 'running'},
                       {'running': False, 'phase': 'saving'}, None):
            with self.subTest(status=status):
                instance = Desktop('.', Path('.'))
                instance.capture, instance.history, instance.window = Mock(), Mock(), Mock()
                instance.capture.port = 12345
                instance.capture.process.poll.side_effect = [None, 0]
                with patch('desktop.request', return_value=status,
                           side_effect=OSError('unavailable') if status is None else None):
                    instance.finish_close()
                saving = status is not None and (status['running'] or status['phase'] == 'saving')
                self.assertEqual(instance.window.evaluate_js.called, saving)
                self.assertEqual(instance.window.hide.called, not saving)
                instance.capture.stop.assert_called_once_with()
                instance.history.stop.assert_not_called()
                instance.window.destroy.assert_called_once_with()
        desktop = Desktop('.', Path('.'))
        desktop.capture = Mock()
        desktop.capture.process.poll.return_value = 0
        desktop.history = Mock()
        desktop.window = Mock()
        with patch('desktop.threading.Thread') as thread:
            self.assertFalse(desktop.on_closing())
            thread.return_value.start.assert_called_once_with()
            # Native closing must return before any blocking WebView2 call.
            desktop.window.set_title.assert_not_called()
            desktop.window.evaluate_js.assert_not_called()
        desktop.finish_close()
        desktop.capture.stop.assert_called_once_with()
        desktop.history.stop.assert_not_called()
        desktop.history.process.terminate.assert_not_called()
        desktop.window.destroy.assert_called_once_with()

    def test_explicit_missing_ios_runtime_is_not_silently_ignored(self):
        from perfcollect.adapters.builtin_platforms import default_ios_backend
        with tempfile.TemporaryDirectory() as folder:
            for setting, detail in (('PERFCOLLECT_IOS_PYTHON', 'iOS Python 不存在'),
                                    ('PERFCOLLECT_IOS_SOURCE', '没有已准备的 Python')):
                with self.subTest(setting=setting):
                    python, env = capture_environment(Path(folder), {
                        'LOCALAPPDATA': folder, setting: str(Path(folder) / 'missing')})
                    self.assertEqual(python, sys.executable)
                    with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(RuntimeError, detail):
                        default_ios_backend()

    def test_stale_ios_marker_is_reported_only_on_ios_discovery(self):
        from perfcollect.workbench.workspace import Preparation
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            marker = root / 'PerfCollect/runtimes/ios-py312/ready.sha256'
            marker.parent.mkdir(parents=True)
            marker.write_text('stale', encoding='ascii')
            with patch.dict(os.environ, {'LOCALAPPDATA': folder}, clear=True), patch('desktop.ServiceProcess') as service:
                Desktop(root, root).prepare_capture_service()
            command = service.call_args.args[0]
            self.assertEqual(command[0], sys.executable)
            with patch.dict(os.environ, service.call_args.kwargs['env'], clear=True):
                harmony = Mock()
                harmony.devices.return_value = []
                prep = Preparation(Mock(), harmony_factory=lambda: harmony)
                self.assertEqual(prep.snapshot()['platform'], 'android')
                self.assertTrue(prep.set_platform('ios')[0])
                prep.refresh()
                self.assertIn('iOS 环境与依赖版本不一致', prep.snapshot()['message'])
                self.assertTrue(prep.set_platform('harmonyos')[0])
                prep.refresh()
                harmony.devices.assert_called_once_with()
                self.assertNotIn('iOS', prep.snapshot()['message'])

    def test_verified_ios_runtime_still_hosts_discovery_and_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'platforms/ios'
            lock = source / 'deployment/requirements-windows-ios-py312.lock'
            lock.parent.mkdir(parents=True)
            lock.write_bytes(b'line\r\n')
            runtime = root / 'PerfCollect/runtimes/ios-py312'
            python = runtime / 'Scripts/python.exe'
            python.parent.mkdir(parents=True)
            python.touch()
            for data in (b'line\n', b'line\r\n'):
                with self.subTest(data=data):
                    (runtime / 'ready.sha256').write_text(hashlib.sha256(data).hexdigest(), encoding='ascii')
                    selected, env = capture_environment(root, {'LOCALAPPDATA': folder})
                    self.assertEqual(selected, str(python))
                    self.assertEqual(env['PERFCOLLECT_IOS_PYTHON'], selected)
                    self.assertEqual(env['PERFCOLLECT_IOS_SOURCE'], str(source))
                    self.assertNotIn('PERFCOLLECT_DESKTOP_IOS_ERROR', env)

    def test_history_process_survives_capture_service_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            capture = WebServer(port=0, output_dir=folder)
            capture.start()
            history = ServiceProcess([sys.executable, '-B',
                str(Path(__file__).resolve().parents[2] / 'collector/history_service.py'),
                '--output', folder, '--ready-file', str(root / 'ready.json')],
                root / 'ready.json', root / 'history.log', owned=False)
            try:
                info = history.wait_ready()
                request(info['port'], '/api/history-lease?client=test', data=b'')
                capture.stop()
                self.assertIsNone(history.process.poll())
                self.assertEqual(request(info['port'], '/api/runs'), [])
            finally:
                capture.stop()
                # This is our isolated test child, with no capture data.
                history.process.terminate()
                history.process.wait(timeout=10)
                history.close_log()
