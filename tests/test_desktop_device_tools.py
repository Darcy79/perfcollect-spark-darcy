import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
import desktop_device_tools as tools


class DeviceToolPreparationTests(unittest.TestCase):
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
