from pathlib import Path
import hashlib,json,sys,tempfile,unittest,zipfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from build_distribution import build_distribution,distribution_files

class DistributionTests(unittest.TestCase):
    def test_manifest_matches_files_and_excludes_local_state(self):
        with tempfile.TemporaryDirectory() as temp:
            output=build_distribution(ROOT,Path(temp)/'source.zip')
            with zipfile.ZipFile(output) as archive:
                names=archive.namelist()
                manifest=json.loads(archive.read('PerfCollectHarmony/distribution-manifest.json'))
                self.assertEqual(len(manifest['files'])+1,len(names))
                for entry in manifest['files']:
                    data=archive.read('PerfCollectHarmony/'+entry['path'])
                    self.assertEqual(entry['sha256'],hashlib.sha256(data).hexdigest())
                    self.assertEqual(entry['bytes'],len(data))
                self.assertIn('PerfCollectHarmony/tools/dashboard.py',names)
                for category, name in (
                    ('diagnostics', 'inspect_app_labels.py'), ('validation', 'replay_harmony.py'),
                    ('research', 'preview_incremental.py'), ('benchmarks', 'compare_batch_profiles.py'),
                ):
                    self.assertIn('PerfCollectHarmony/tools/' + name, names)
                    self.assertIn(f'PerfCollectHarmony/tools/{category}/{name}', names)
                self.assertTrue(all(not any(segment in name.split('/') for segment in ('docs-local','probe-output','collector','.git','.github','__pycache__','.codex','.agents')) for name in names))
                self.assertFalse(any(name.endswith('AGENTS.md') for name in names))

    def test_identical_source_is_reproducible_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            a=build_distribution(ROOT,Path(temp)/'a.zip');b=build_distribution(ROOT,Path(temp)/'b.zip')
            self.assertEqual(a.read_bytes(),b.read_bytes())
            before=a.read_bytes()
            with self.assertRaises(FileExistsError):build_distribution(ROOT,a)
            self.assertEqual(before,a.read_bytes())
            self.assertFalse(list(Path(temp).glob('.harmony-dist-*')))

    def test_partial_failure_never_publishes_zip(self):
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'source.zip'
            with patch.object(zipfile.ZipFile,'writestr',side_effect=OSError('disk full')):
                with self.assertRaises(OSError):build_distribution(ROOT,output)
            self.assertFalse(output.exists());self.assertFalse(list(Path(temp).glob('.harmony-dist-*')))

    def test_missing_fixed_file_is_explicit_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):distribution_files(Path(temp))

    def test_file_allowlist_does_not_include_unrecognized_fixture(self):
        files=[p.relative_to(ROOT).as_posix() for p in distribution_files(ROOT)]
        fixture_files=[p for p in files if p.startswith('tests/fixtures/')]
        self.assertEqual(['tests/fixtures/README.md'],fixture_files)
