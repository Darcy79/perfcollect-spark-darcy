"""Offline safety and round trips for the sealed segments container."""
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

from perfcollectios import segment_bundle as bundle


LIMITS = {'max_files': 64, 'max_bytes': 1024**2}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def sealed_files(content=b'{}\n', *, source='sysmon', version=2, segments=1):
    result = {}
    prior = None
    index = 'observations.jsonl' if version == 2 else 'payloads.jsonl'
    fmt = 'ios-continuous-observation-seal-v2' if version == 2 else 'ios-continuous-raw-seal-v1'
    for segment in range(segments):
        name = f'{source}/{segment:06d}/'
        payload = {'file': index, 'length': len(content), 'sha256': sha(content), 'failed': False}
        raw = json.dumps({'source': source, 'segment_id': segment, 'format': fmt,
            'files': [payload], 'first_source_seq': segment + 1, 'last_source_seq': segment + 1,
            'previous_raw_seal_sha256': prior}).encode()
        prior = sha(raw)
        derived = json.dumps({'source': source, 'segment_id': segment,
            'format': 'ios-continuous-derived-seal-v1', 'files': [],
            'last_derived_source_seq': segment + 1, 'raw_seal_sha256': prior}).encode()
        result.update({name + index: content, name + 'raw-seal.json': raw, name + 'derived-seal.json': derived})
    return result


class SegmentBundleTests(unittest.TestCase):
    def setUp(self):
        self.native = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tree = self.native / 'segments'
        self.archive = self.native / 'segments.zip'
        self.target = self.native / 'extract' / 'segments'
        self.target.parent.mkdir()

    def write_tree(self, entries):
        for name, data in entries.items():
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def write_zip(self, entries):
        with zipfile.ZipFile(self.archive, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, data in (entries.items() if isinstance(entries, dict) else entries):
                archive.writestr(name, data)

    def read_tree(self, root):
        return {path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob('*') if path.is_file()}

    def test_round_trip_preserves_member_paths_and_bytes(self):
        entries = sealed_files(segments=2) | sealed_files(source='graphics', version=1)
        self.write_tree(entries)
        catalog = self.native / 'segments.jsonl'
        catalog.write_bytes(b'catalog outside the container')
        self.assertTrue(bundle.pack_segments(self.native, **LIMITS))
        self.assertFalse(self.tree.exists())
        self.assertTrue(bundle.pack_segments(self.native, **LIMITS))
        bundle.unpack_segments(self.archive, self.target, **LIMITS)
        self.assertEqual(self.read_tree(self.target), entries)
        self.assertEqual(catalog.read_bytes(), b'catalog outside the container')
        with self.assertRaises(FileExistsError):
            bundle.unpack_segments(self.archive, self.target, **LIMITS)

    def test_reads_real_archive_writer_seals(self):
        from perfcollectios.continuous_codec import encode
        from perfcollectios.continuous_storage import Archive
        from test_continuous_storage import request

        native = self.native / 'actual-native'
        archive = Archive(native, request())
        try:
            source = archive.sources['sysmon']
            source.append_native('plist', {}, 1000, encoded_payload=encode({}))
            source.finish_raw()
            source.commit_derived(source.read_next())
            source.finish_derived()
        finally:
            archive.close()
        expected = self.read_tree(native / 'segments')
        self.assertTrue(bundle.pack_segments(native, **LIMITS))
        bundle.unpack_segments(native / 'segments.zip', self.target, **LIMITS)
        self.assertEqual(self.read_tree(self.target), expected)

    def test_zip64_directory_round_trip(self):
        entries = sealed_files(b'a' * 9999)
        self.write_tree(entries)
        with patch.object(zipfile, 'ZIP64_LIMIT', 64):
            self.assertTrue(bundle.pack_segments(self.native, **LIMITS))
        bundle.unpack_segments(self.archive, self.target, **LIMITS)
        self.assertEqual(self.read_tree(self.target), entries)

    def test_concurrent_publication_does_not_overwrite_or_remove_source(self):
        entries = sealed_files()
        self.write_tree(entries)

        def publish_winner(temporary, final):
            final.write_bytes(temporary.read_bytes())
            raise FileExistsError(final)

        with patch.object(bundle.os, 'link', side_effect=publish_winner):
            self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.read_tree(self.tree), entries)
        winning_zip = self.archive.read_bytes()
        self.assertTrue(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.archive.read_bytes(), winning_zip)

    def test_does_not_publish_unsealed_tampered_or_extra_file(self):
        entries = sealed_files()
        self.write_tree(entries)
        raw = self.tree / 'sysmon/000000/raw-seal.json'
        data = raw.read_bytes()
        raw.unlink()
        self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        raw.write_bytes(data)
        path = self.tree / 'sysmon/000000/observations.jsonl'
        path.write_bytes(b'xx\n')
        self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        path.write_bytes(b'{}\n')
        (path.parent / 'source-status.jsonl').write_bytes(b'not declared by either seal')
        self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        self.assertFalse(self.archive.exists())
        self.assertTrue(path.exists())

    def test_interrupted_retirement_keeps_complete_source_and_can_retry(self):
        entries = sealed_files()
        self.write_tree(entries)
        rename = Path.rename

        def busy(path, target):
            if path == self.tree:
                raise PermissionError('reader holds directory open')
            return rename(path, target)

        with patch.object(Path, 'rename', busy):
            self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.read_tree(self.tree), entries)
        self.assertTrue(self.archive.is_file())
        original_zip = self.archive.read_bytes()
        self.assertTrue(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.archive.read_bytes(), original_zip)
        self.assertFalse(self.tree.exists())

    def test_does_not_replace_an_existing_different_valid_bundle(self):
        entries = sealed_files()
        self.write_tree(entries)
        self.write_zip(sealed_files(b'[]\n'))
        previous = self.archive.read_bytes()
        self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.archive.read_bytes(), previous)
        self.assertEqual(self.read_tree(self.tree), entries)

    def test_failed_verification_keeps_all_source_files(self):
        entries = sealed_files()
        self.write_tree(entries)
        with patch.object(bundle, '_archive_entries', side_effect=ValueError('verify failed')):
            self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        self.assertEqual(self.read_tree(self.tree), entries)
        self.assertFalse(self.archive.exists())
        self.assertEqual(list(self.native.glob('.segments-*')), [])

    def test_rejects_links_and_reparse_point_metadata(self):
        entries = sealed_files()
        self.write_tree(entries)
        child = self.tree / 'sysmon/000000/observations.jsonl'
        original = Path.lstat

        def reparse(path):
            if path == child:
                info = original(path)
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=info.st_mode,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, 'lstat', reparse):
            self.assertFalse(bundle.pack_segments(self.native, **LIMITS))
        link = zipfile.ZipInfo('network/000000/observations.jsonl')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.write_zip([*entries.items(), (link, b'outside')])
        with self.assertRaises(ValueError):
            bundle.unpack_segments(self.archive, self.target, **LIMITS)
        self.assertFalse(self.target.exists())

    def test_rejects_paths_and_duplicate_zip_members(self):
        entries = sealed_files()
        for name in ('../outside', r'sysmon\000000\observations.jsonl', '/sysmon/000000/observations.jsonl',
                     'Sysmon/000000/observations.jsonl', 'sysmon/0/observations.jsonl',
                     'sysmon/000000/observations.jsonl'):
            with self.subTest(name=name), warnings.catch_warnings():
                warnings.simplefilter('ignore', UserWarning)
                self.write_zip([*entries.items(), (name, b'extra')])
                with self.assertRaises(ValueError):
                    bundle.unpack_segments(self.archive, self.target, **LIMITS)
                self.assertFalse(self.target.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_rejects_count_and_inflated_size_before_extracting(self):
        self.write_zip(sealed_files(b'a' * (128 * 1024)))
        for limits in ({'max_files': 2, 'max_bytes': 1024**2},
                       {'max_files': 64, 'max_bytes': 16 * 1024}):
            with self.subTest(limits=limits), patch.object(bundle, '_copy', side_effect=AssertionError('read payload')):
                with self.assertRaises(ValueError):
                    bundle.unpack_segments(self.archive, self.target, **limits)
        self.assertFalse(self.target.exists())

    def test_rejects_correct_crc_with_wrong_seal_sha(self):
        entries = sealed_files()
        entries['sysmon/000000/observations.jsonl'] = b'[]\n'
        self.write_zip(entries)
        with self.assertRaises(ValueError):
            bundle.unpack_segments(self.archive, self.target, **LIMITS)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_existing_destination_is_preserved(self):
        self.write_zip(sealed_files())
        self.target.mkdir()
        existing = self.target / 'existing'
        existing.write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            bundle.unpack_segments(self.archive, self.target, **LIMITS)
        self.assertEqual(existing.read_bytes(), b'existing')

