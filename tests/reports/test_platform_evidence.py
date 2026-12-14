import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from perfcollect.storage.platform_evidence import archive_files, evidence_status, manifest_path


class StreamArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.report = self.root/'capture.jsonl'
        self.sidecar = self.root/'stream-session.native.jsonl'
        self.sidecar.write_bytes(b'synthetic decoded evidence\n')
        self.rows = [{'session_id':'session'}]
        self.manifest = {'session_id':'session','complete':True,'files':[{
            'file':self.sidecar.name,'bytes':self.sidecar.stat().st_size,
            'sha256':hashlib.sha256(self.sidecar.read_bytes()).hexdigest()}]}
        self.save()

    def save(self):
        manifest_path(self.report).parent.mkdir(exist_ok=True)
        manifest_path(self.report).write_text(json.dumps(self.manifest),encoding='utf-8')

    def tearDown(self):
        self.temp.cleanup()

    def test_verified_bundle_survives_folder_move(self):
        self.assertEqual(archive_files(self.report,self.rows)[1],self.sidecar.resolve())
        import shutil
        moved=self.root/'moved'; moved.mkdir()
        for path in (self.sidecar,manifest_path(self.report)):
            shutil.copy2(path,moved/path.name)
        self.assertTrue(evidence_status(moved/self.report.name,self.rows)['complete'])

    def test_missing_and_modified_evidence_is_incomplete(self):
        self.sidecar.write_bytes(b'altered')
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])
        self.sidecar.unlink()
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])

    def test_traversal_and_wrong_session_are_rejected(self):
        self.manifest['files'][0]['file']='../outside'
        self.save()
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])
        self.manifest['session_id']='other'; self.save()
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])

    def test_changed_report_reference_is_not_accepted(self):
        rows=self.rows+[{'event':'sample_batch','payload':{'raw_evidence':{'text':json.dumps({
            'native_evidence_ref':{'packet':{'file':'wrong'}}})}}}]
        self.assertFalse(evidence_status(self.report,rows)['complete'])


class OwnedArchiveTests(unittest.TestCase):
    def setUp(self):
        from fixtures.owned_evidence_fixture import write_owned_report
        self.temp=tempfile.TemporaryDirectory()
        self.report,self.rows=write_owned_report(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_chart_read_skips_expensive_verification_without_claiming_verified(self):
        from unittest.mock import patch
        from platform_capture import read_report_rows
        with patch('perfcollect.storage.platform_evidence.evidence_status', side_effect=AssertionError('must not verify')):
            rows=read_report_rows(self.report, verify_evidence=False)
        self.assertTrue(rows[0]['evidence_status']['verification_pending'])
        self.assertFalse(rows[0]['evidence_status']['complete'])
        self.assertEqual(rows[1:],self.rows[1:])

    def test_portable_three_files_and_changed_reference(self):
        import shutil
        from perfcollect.storage.platform_evidence import requires_archive
        for mode in ('controlled_app_owned_n60','app_recording'):
            self.rows[1]['payload']['capture_mode']=mode
            self.assertTrue(requires_archive(self.rows))
            self.assertEqual(len(archive_files(self.report,self.rows)),3)
        self.assertEqual(len(archive_files(self.report,self.rows)),3)
        moved=Path(self.temp.name)/'history'
        shutil.copytree(self.report.parent/'owned-raw',moved/'owned-raw')
        shutil.copy2(self.report,moved/self.report.name)
        self.assertTrue(evidence_status(moved/self.report.name,self.rows)['complete'])
        self.rows[2]['payload']['raw_evidence']['text']='{}'
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])

    def test_modified_raw_and_escape_are_rejected(self):
        (self.report.parent/'owned-raw/raw.bin').write_bytes(b'changed')
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])
        self.rows[-1]['payload']['spool_archive']['directory']='../outside'
        self.assertFalse(evidence_status(self.report,self.rows)['complete'])

    def test_long_manual_recording_verifies_the_last_referenced_segment(self):
        from fixtures.owned_evidence_fixture import write_owned_report
        report,rows=write_owned_report(Path(self.temp.name)/'long', segment_count=10601)
        self.assertTrue(evidence_status(report,rows)['complete'])
        from perfcollect.storage.capture_storage import compress_closed_file
        from perfcollect.adapters.harmonyos.harmony_backend import HarmonyBackend
        archive=rows[-1]['payload']['spool_archive']
        raw_path=report.parent/'owned-raw/raw.bin'
        self.assertFalse(compress_closed_file(raw_path,expected_sha256='incorrect'))
        self.assertTrue(raw_path.is_file())
        backend=HarmonyBackend.__new__(HarmonyBackend)
        backend.configure_capture_output(report)
        end=dict(rows[-1]['payload'], status='cancelled', termination_kind='user_stop',
                 remote_cleanup='owned_exit_observed', transport={'local_process_reaped':True})
        backend._pack_closed_spool(rows[0]['session_id'],dict(end,status='failed'))
        self.assertTrue(raw_path.is_file())
        self.assertTrue(compress_closed_file(raw_path,expected_sha256=archive['files'][0]['sha256']))
        self.assertTrue(evidence_status(report,rows)['complete'])
        backend._pack_closed_spool(rows[0]['session_id'],end)
        self.assertTrue((raw_path.parent/'segments.jsonl.gz').is_file())
        self.assertTrue(evidence_status(report,rows)['complete'])
        raw=rows[2]['payload']['raw_evidence']
        ref=json.loads(raw['text'])
        ref['owned_spool_ref']['through_segment']['offset']+=1
        raw.update(text=json.dumps(ref), owned_spool_ref=ref['owned_spool_ref'])
        self.assertFalse(evidence_status(report,rows)['complete'])

    def test_owned_cli_replay_preserves_directory_and_verifies_evidence(self):
        from platform_cli import main
        from platform_capture import read_report_rows
        output=self.report.parent/'replay'
        self.assertEqual(main(['--replay',str(self.report),'--output',str(output)]),0)
        target=next(output.glob('harmonyos/**/perfcollect_*.jsonl'))
        self.assertTrue(read_report_rows(target)[0]['evidence_status']['complete'])
