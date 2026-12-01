"""Logical spool hashes and point offsets survive gzip or a mixed directory."""

import gzip
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from perfcollectharmony.raw_spool import RawSpool, open_owned_spool_file, owned_spool_archive, verify_owned_spool_archive
from tools.replay_owned_library import check_indexed_raw


def finalize(directory):
    spool = RawSpool(Path(directory) / 'owned-raw')
    segments = [spool.append('stdout', b'native-data\n', 10), spool.append('stderr', b'notes', 11)]
    spool.finish({'raw_complete': False})
    return spool.path, segments, owned_spool_archive(spool.path, 'offline')


def gzip_sidecar(path):
    sidecar = path.with_name(path.name + '.gz')
    sidecar.write_bytes(gzip.compress(path.read_bytes(), compresslevel=1))
    path.unlink()
    return sidecar


class RawSpoolArchiveTests(unittest.TestCase):
    def test_plain_mixed_and_compressed_files_keep_logical_archive_and_point_offsets(self):
        names = ('raw.bin', 'segments.jsonl')
        for compressed in ((), names[:1], names[1:], names):
            with self.subTest(compressed=compressed), tempfile.TemporaryDirectory() as directory:
                path, segments, archive = finalize(directory)
                manifest = (path / 'manifest.json').read_bytes()
                for name in compressed:
                    gzip_sidecar(path / name)
                self.assertEqual(archive, verify_owned_spool_archive(path, archive, 'offline'))
                self.assertFalse(archive['raw_complete'])
                self.assertEqual(17, check_indexed_raw(path))
                with open_owned_spool_file(path, 'raw.bin') as stream:
                    stream.seek(segments[1]['offset'])
                    self.assertEqual(b'notes', stream.read(segments[1]['bytes']))
                self.assertEqual(manifest, (path / 'manifest.json').read_bytes())

    def test_plain_file_takes_precedence_over_even_an_invalid_gzip_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            path, _, archive = finalize(directory)
            (path / 'raw.bin.gz').write_bytes(b'partial gzip')
            self.assertEqual(archive, verify_owned_spool_archive(path, archive, 'offline'))

    def test_truncated_and_changed_gzip_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path, _, archive = finalize(directory)
            compressed = gzip_sidecar(path / 'raw.bin')
            original = compressed.read_bytes()
            compressed.write_bytes(original[:-3])
            with self.assertRaisesRegex(ValueError, 'invalid owned spool gzip file'):
                verify_owned_spool_archive(path, archive, 'offline')
            compressed.write_bytes(gzip.compress(b'X' + b'native-data\nnotes'[1:], compresslevel=1))
            with self.assertRaisesRegex(ValueError, 'integrity mismatch'):
                verify_owned_spool_archive(path, archive, 'offline')

    def test_decompressed_size_is_bounded_and_manifest_stays_plain(self):
        with tempfile.TemporaryDirectory() as directory:
            path, _, _ = finalize(directory)
            gzip_sidecar(path / 'raw.bin')
            with patch.dict('perfcollectharmony.raw_spool._SPOOL_FILE_LIMITS', {'raw.bin': 16}):
                with self.assertRaisesRegex(ValueError, 'logical file exceeds size limit'):
                    owned_spool_archive(path, 'offline')
            gzip_sidecar(path / 'manifest.json')
            with self.assertRaises(FileNotFoundError):
                owned_spool_archive(path, 'offline')
