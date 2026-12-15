import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import perfcollect.workbench.desktop_device_tools as tools


class DeviceToolPreparationTests(unittest.TestCase):
    def test_offline_archives_preserve_import_and_download_fallbacks(self):
        for platform, exe in tools.EXECUTABLES.items():
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                archive = root / 'runtime-offline' / 'vendor.zip'
                archive.parent.mkdir()
                member = f'bin/{exe}'
                with zipfile.ZipFile(archive, 'w') as bundle:
                    for name in (exe, 'libusb_shared.dll', 'NOTICE.txt'):
                        bundle.writestr(f'bin/{name}', b'fixture')
                data = archive.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                manifest = root / 'platforms' / platform / 'deployment/windows-tool.json'
                manifest.parent.mkdir(parents=True)
                url = 'https://example.invalid/vendor.zip'
                manifest.write_text(json.dumps(dict(url=url, version='test', sha256=digest, member=member)))
                with patch.object(tools, 'ROOT', root), patch.dict(os.environ, LOCALAPPDATA=folder), \
                     patch.object(tools, '_check'), patch.object(tools, '_download') as download:
                    bad = root / 'bad.zip'
                    bad.write_bytes(b'bad')
                    with self.assertRaisesRegex(ValueError, '校验失败'):
                        tools.prepare_device_tool(platform, bad)
                    tools.prepare_device_tool(platform)
                    dest = root / 'PerfCollect/device-tools' / platform / digest
                    self.assertEqual((dest / exe).read_bytes(), b'fixture')
                    archive.write_bytes(b'broken')
                    tools.prepare_device_tool(platform)
                    download.assert_not_called()
                    download.side_effect = lambda _, target, progress: target.write_bytes(data)
                    with patch.dict(os.environ, LOCALAPPDATA=str(root / 'fresh')):
                        tools.prepare_device_tool(platform)
                    download.assert_called_once()

    def test_pinned_import_rollback_and_cached_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / 'tool.zip'
            with zipfile.ZipFile(archive, 'w') as bundle:
                bundle.writestr('platform-tools/adb.exe', b'fixture')
                bundle.writestr('platform-tools/AdbWinApi.dll', b'companion')
                bundle.writestr('docs/unrelated.txt', b'excluded')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            manifest = root / 'platforms/android/deployment/windows-tool.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps(dict(url='https://example.invalid/', version='test',
                                                sha256=digest, member='platform-tools/adb.exe')))
            dest = root / 'PerfCollect/device-tools/android' / digest
            with patch.object(tools, 'ROOT', root), patch.dict(os.environ, LOCALAPPDATA=folder), \
                 patch.object(tools, '_check') as check, patch.object(tools, '_download') as download:
                damaged = root / 'bad.zip'
                damaged.write_bytes(b'damaged')
                with self.assertRaisesRegex(ValueError, '校验失败'):
                    tools.prepare_device_tool('android', damaged)
                check.assert_not_called()
                check.side_effect = OSError('failed to launch')
                with self.assertRaises(OSError):
                    tools.prepare_device_tool('android', archive)
                self.assertFalse(dest.exists())
                check.side_effect = None
                tools.prepare_device_tool('android', archive)
                self.assertEqual({p.name for p in dest.iterdir()}, {'adb.exe', 'AdbWinApi.dll'})
                tools.prepare_device_tool('android')
                download.assert_not_called()
