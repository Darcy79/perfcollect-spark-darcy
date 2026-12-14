"""Public lifecycle must work when Android implementations cannot be imported."""
import ast
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
CORE = ('perfcollect.workbench.web', 'perfcollect.workbench.workspace', 'perfcollect.adapters.workspace_targets', 'perfcollect.adapters.workspace_platforms',
        'perfcollect.adapters.platform_workspace', 'perfcollect.capture.platform_capture_policy', 'platform_capture',
        'perfcollect.capture.platform_live', 'perfcollect.storage.capture_storage', 'perfcollect.capture.capture_output_scope', 'perfcollect.capture.capture_outcome',
        'perfcollect.capture.capture_session', 'perfcollect.capture.capture_ui', 'perfcollect.reports.report_outputs', 'perfcollect.capture.runtime_health', 'perfcollect.capture.sampling')


class PlatformIsolationTests(unittest.TestCase):
    def test_android_package_imports_from_root_and_preserves_module_identity(self):
        code = """import importlib, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
first = importlib.import_module(sys.argv[1])
assert first is importlib.import_module('platforms.android.android_capture')
assert first is importlib.import_module('android_capture')
assert first is importlib.import_module('collector.android_capture')
assert Path(first.__file__).resolve().is_relative_to(Path.cwd() / 'platforms/android')
"""
        for name in ('platforms.android.android_capture', 'collector.android_capture'):
            with self.subTest(name=name):
                subprocess.run([sys.executable, '-I', '-B', '-c', code, name], cwd=ROOT, check=True)

    def test_core_has_no_direct_device_implementation_imports(self):
        for module in CORE:
            path = ROOT / 'collector' / (module.replace('.', '/') + '.py')
            tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            for node in ast.walk(tree):
                names = ([node.module or ''] if isinstance(node, ast.ImportFrom) else
                         [item.name for item in node.names] if isinstance(node, ast.Import) else [])
                for name in names:
                    root = name.split('.')[0]
                    self.assertFalse(name.startswith(('android_', 'harmony_', 'platforms.android', 'perfcollect.adapters.harmonyos')) or
                                     root in ('adb', 'metrics', 'pidresolver', 'probe', 'wireless'),
                                     f'{path.name}:{node.lineno}: {name}')

    def test_without_android_can_capture_and_read_history_over_http(self):
        script = r'''
import importlib.abc, sys, tempfile, threading, time, json, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tests'))
class NoDevices(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(('android_', 'harmony_', 'perfcollectharmony', 'platforms.android', 'perfcollect.adapters.harmonyos')) or fullname.split('.')[0] in ('adb', 'metrics', 'pidresolver', 'probe', 'wireless'):
            raise ImportError('device implementation blocked: ' + fullname)
sys.meta_path.insert(0, NoDevices())
from perfcollect.workbench.web import WebServer
from perfcollect.workbench.workspace import Preparation
from perfcollect.adapters.workspace_platforms import WorkspacePlatform
from perfcollect.capture.platform_capture_policy import ApplicationCapturePolicy
from perfcollect.adapters.platform_workspace import run_platform_capture
from fixtures.platform_fake_backend import FakeBackend, PACKAGE
def wait(predicate):
    deadline = time.monotonic() + 4
    while not predicate():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(.01)
with tempfile.TemporaryDirectory() as root:
    web = WebServer(port=0, output_dir=root)
    backend = FakeBackend()
    registration = WorkspacePlatform(devices=backend.devices, prepare=lambda serial, *args: backend.prepare(serial),
        reset=lambda:None, capture=lambda *args:None)
    prep = Preparation(web, platforms={'harmonyos': registration})
    web.preparation = prep
    prep.refresh()
    assert prep.snapshot()['devices'][0]['serial'] == 'FAKE-HARMONY'
    assert prep.choose('FAKE-HARMONY')[0] and prep.ready.wait(2)
    policy = ApplicationCapturePolicy(lambda target, pattern: None if target == PACKAGE else 'invalid',
                                      'Fixture connection', 'Choose target')
    results = []
    def capture():
        results.append(run_platform_capture(web, prep.serial, backend, platform='harmonyos', policy=policy))
    port = web.start()
    thread = threading.Thread(target=capture)
    thread.start()
    def request(path, post=False):
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), method='POST' if post else 'GET')
        with urllib.request.urlopen(req, timeout=3) as response: return json.load(response)
    try:
        wait(lambda:web.status.get('phase') == 'waiting')
        assert request('/api/device-apps')['ok']
        assert web.switch_cb(PACKAGE, '')[0]
        assert request('/api/start', True)['ok']
        wait(lambda:web.status.get('platform_samples') == 2)
        assert request('/api/stop', True)['ok']
        thread.join(4)
        assert not thread.is_alive() and results[0].status == 'complete'
        runs = request('/api/runs')
        assert runs, runs
        rows = request('/api/report?name=' + web.status['report_name'])
        assert rows[0]['format'] == 'perfcollect-platform-v1'
        assert rows[-1]['payload']['sample_count'] == 2
        assert not any(name.startswith('android_') for name in sys.modules)
    finally:
        if web._stop_cb: web._stop_cb()
        thread.join(4)
        web.stop()
'''
        result = subprocess.run([sys.executable, '-c', script], cwd=ROOT,
                                env={**__import__('os').environ, 'PYTHONPATH': str(ROOT / 'collector')},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
