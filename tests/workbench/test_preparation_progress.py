"""Real preparation entry points, with temporary storage and no physical devices."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import zipfile

from desktop import Desktop, WindowAPI
from perfcollect.workbench import desktop_device_tools as tools
from perfcollect.workbench.workspace import Preparation


class PreparationProgressTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = Desktop(self.root, self.root)
        self.host.window = Mock()
        self.host.window.get_current_url.return_value = 'http://127.0.0.1:2345/?desktop=1'
        self.host.capture = Mock(port=2345)
        self.api = WindowAPI(self.host)

    def test_initial_request_is_native_only_and_consumed_once(self):
        window = self.host.window
        window.get_current_url.return_value = 'http://127.0.0.1:2345/?first-setup=ios'
        self.assertEqual(self.api.take_initial_setup(), '')
        for platform in ('android', 'ios', 'harmonyos'):
            host = Desktop(self.root, self.root, first_setup=platform)
            host.window, host.capture = window, self.host.capture
            api = WindowAPI(host)
            with patch('desktop.ServiceProcess') as service:
                host.new_capture_service('python', {}, self.root / 'ready')
                cmd = service.call_args.args[0]
                self.assertEqual(cmd[cmd.index('--desktop-platform') + 1], platform)
            initial = Preparation(Mock(), initial_platform=platform)
            self.assertEqual(initial.snapshot()['platform'], platform)
            self.assertIsNone(initial.backends.android_instance)
            self.assertIsNone(initial.backends.ios)
            self.assertIsNone(initial.backends.harmony)
            window.get_current_url.return_value = 'http://127.0.0.1:2345/report.html'
            self.assertEqual(api.take_initial_setup(), '')
            window.get_current_url.return_value = 'http://127.0.0.1:2345/'
            self.assertEqual(api.take_initial_setup(), platform)
            self.assertEqual(api.take_initial_setup(), '')

    def test_tool_progress_uses_observed_bytes_and_preserves_checks(self):
        for platform, exe in tools.EXECUTABLES.items():
            with self.subTest(platform=platform):
                data = io.BytesIO()
                with zipfile.ZipFile(data, 'w') as archive:
                    archive.writestr('bin/' + exe, bytes(300000))
                    if platform == 'harmonyos':
                        archive.writestr('bin/libusb_shared.dll', b'fixture')
                        archive.writestr('bin/NOTICE.txt', b'fixture')
                payload = data.getvalue()
                fixture = self.root / 'platforms' / platform / 'deployment/windows-tool.json'
                fixture.parent.mkdir(parents=True)
                fixture.write_text(json.dumps(dict(member='bin/' + exe, version='fixture',
                    url='https://example.invalid/source.zip', sha256=hashlib.sha256(payload).hexdigest())))
                events = []
                update = self.host.setup_progress.update
                def observe(*args):
                    update(*args)
                    events.append(self.api.preparation_progress())
                prep = dict(platform=platform, preparation_action='prepare_' + platform)
                missing = {'/api/status': {'phase':'prepare'}, '/api/preparation': prep}
                response = io.BytesIO(payload)
                response.length = len(payload)
                response.geturl = lambda: 'https://example.invalid/source.zip'
                with patch.object(tools, 'ROOT', self.root), patch.dict(os.environ, LOCALAPPDATA=str(self.root)), \
                     patch.object(tools, '_check') as check, patch.object(tools.urllib.request, 'urlopen', return_value=response), \
                     patch('desktop.request', side_effect=lambda port, path, **kw: missing[path]), \
                     patch.object(self.host.setup_progress, 'update', side_effect=observe):
                    self.assertEqual(self.api.prepare_device_tool(platform), {'ok':True, 'installed':True})
                    check.assert_called_once()
                self.assertEqual(self.api.preparation_progress(), {})
                self.assertTrue(all(e['platform'] == platform and e['operation'] == 'tool' for e in events))
                points = [(e['received'], e['total']) for e in events if e['received']]
                self.assertGreaterEqual(len(points), 2)
                self.assertEqual(points[-1], (len(payload), len(payload)))
                self.assertEqual([e['stage'] for e in events[-3:]], ['verify','install','validate'])

    def test_download_without_content_length_is_indeterminate(self):
        data = io.BytesIO(b'zip')
        data.geturl = lambda: 'https://example.invalid/tool.zip'
        updates = []
        with patch.object(tools.urllib.request, 'urlopen', return_value=data):
            tools._download(data.geturl(), self.root/'tool.zip', lambda *args: updates.append(args))
        self.assertEqual(updates[-1], ('download', 3, None))

    def test_native_busy_failure_and_foreign_pages_cannot_leak_a_task(self):
        prep = dict(platform='android', preparation_action='prepare_android')
        missing = {'/api/status': {'phase':'prepare'}, '/api/preparation': prep}
        entered, resume = threading.Event(), threading.Event()
        def blocked(platform, archive, *, progress):
            progress('download', 40, 80)
            entered.set()
            resume.wait(4)
            raise TimeoutError('private path')
        results = []
        with patch('desktop.request', side_effect=lambda port, path, **kw: missing[path]), \
             patch.object(tools, 'prepare_device_tool', side_effect=blocked):
            thread = threading.Thread(target=lambda: results.append(self.api.prepare_device_tool('android')))
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(self.api.prepare_ios_usb()['ok'])
                for url in ('http://127.0.0.1:2345/report.html', 'http://127.0.0.1:6666/'):
                    self.host.window.get_current_url.return_value = url
                    self.assertEqual(self.api.preparation_progress(), {})
                self.host.window.get_current_url.return_value = 'http://127.0.0.1:2345/'
                state = self.api.preparation_progress()
                self.assertEqual(state['received'], 40)
                self.assertEqual(state['operation'], 'tool')
                state['received'] = 99
                self.assertEqual(self.api.preparation_progress()['received'], 40)
            finally:
                resume.set()
                thread.join(4)
        self.assertFalse(results[0]['ok'])
        self.assertNotIn('private path', results[0]['error'])
        self.assertEqual(self.api.preparation_progress(), {})
        self.assertFalse(self.host.update_lock.locked())

    def test_ios_installer_only_exposes_approved_stages_and_disposes_files(self):
        snapshots = []
        files = []
        def invoke(cmd, **kwargs):
            file = Path(kwargs['env']['PERFCOLLECT_SETUP_PROGRESS'])
            files.append(file)
            self.assertEqual(file.parent, self.root)
            for stage in ('runtime', 'components', 'private data', 'validate'):
                file.write_text(stage)
                snapshots.append(self.api.preparation_progress()['stage'])
        for kind in ('usb', 'wireless'):
            self.host.setup_progress.begin('ios', 'ios_' + kind)
            with patch.dict(os.environ, SystemRoot=str(self.root)), patch('desktop.subprocess.run', side_effect=invoke):
                self.host._install_ios_runtime(kind, self.root / (kind+'.log'))
            self.assertEqual(snapshots[-4:], ['runtime','components','components','validate'])
            self.assertFalse(files[-1].exists())
            self.host.setup_progress.end()
            self.assertEqual(self.api.preparation_progress(), {})
        self.assertNotEqual(files[0],files[1])
