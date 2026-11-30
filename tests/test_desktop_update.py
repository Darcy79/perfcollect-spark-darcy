import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
import desktop_update as update


class ReleaseUpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.job = self.root / 'job'
        staged = self.job / 'incoming'
        staged.mkdir(parents=True)
        for path, content, build in [(self.root, b'original', 1), (staged, b'replacement', 2)]:
            (path / 'managed').write_bytes(content)
            (path / update.RECEIPT).write_text(json.dumps(dict(build=build, files={
                'managed': update.digest(path / 'managed')})), encoding='utf8')

    def test_replace_only_managed_files(self):
        (self.root / 'report.jsonl').write_text('user report')
        update.install(self.root, self.job)
        self.assertEqual((self.root / 'managed').read_bytes(), b'replacement')
        self.assertEqual((self.root / 'report.jsonl').read_text(), 'user report')
        self.assertEqual(update.read_json(self.root / update.RECEIPT)['build'], 2)

    def test_failed_switch_restores_previous_files(self):
        replace = update.replace_retry
        def fail_once(src, dest):
            if src == self.job / 'incoming' / update.RECEIPT:
                raise PermissionError('locked')
            replace(src, dest)
        with patch.object(update, 'replace_retry', fail_once), self.assertRaises(PermissionError):
            update.install(self.root, self.job)
        self.assertEqual((self.root / 'managed').read_bytes(), b'original')
        self.assertEqual(update.read_json(self.root / update.RECEIPT)['build'], 1)

    def test_reject_modified_local_file(self):
        (self.root / 'managed').write_bytes(b'custom')
        with self.assertRaises(ValueError):
            update.install(self.root, self.job)
        self.assertEqual((self.root / 'managed').read_bytes(), b'custom')
