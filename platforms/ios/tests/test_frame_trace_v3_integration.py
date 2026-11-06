import hashlib
import json
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src'),str(ROOT/'tests')]
import test_frame_trace_decode as fixtures
from tools import analyze_frame_trace as analyzer


def blob(tail_length=16,config_tag=0x8006):
    cpu=plistlib.dumps({'max_cpus':2,'physical_cpus':2,'active_cpus':2,'max_dies':1,'max_clusters':1,
        'kind_by_cpu':[1,1],'die_by_cpu':[0,0],'cluster_by_cpu':[0,0],'boot_uuid':'synthetic-boot'},fmt=plistlib.FMT_BINARY)
    config=plistlib.dumps({'kdebug_coprocessor_tracing':True,'kdebug_continuous_time':False,'kdebug_wrapping':True,
        'kdebug_procfilt_mode':0,'owner_pid':1,'kdebug_typefilter':bytes(16)},fmt=plistlib.FMT_BINARY)
    child=struct.pack('<IIQ',0x8c00,0x80001,len(cpu))+cpu
    child+=bytes(-(56+len(child))%8)
    child+=struct.pack('<IIQ',0x8c01,0,tail_length)+bytes(tail_length)
    header=struct.pack('<IIQIIQQIIII',0x55aa0300,1,40+len(child),9,2,100,0,0,0,0,1)
    return header+child+struct.pack('<IIQ',config_tag,0x40001,len(config))+config


def capture(root,*,tail_length=16,config_tag=0x8006,failed=False):
    source=fixtures.AnalyzerContractTests().make_fixture(root,complete=not failed)
    native=fixtures.make_trace([fixtures.record(0x31800318,100,cpuid=20),fixtures.record(0x31800318,200,cpuid=1)])
    control=plistlib.dumps({'k':7,'sm':{'actionIDs':[0],'triggerIDs':[1],'triggerUUIDs':['synthetic'],
                                     'ktrace':blob(tail_length,config_tag)}},fmt=plistlib.FMT_BINARY)
    blocks=[native,control];offset=0;refs=[]
    for seq,data in enumerate(blocks):
        refs.append({'seq':seq,'offset':offset,'length':len(data),'sha256':hashlib.sha256(data).hexdigest(),
                     'host_received_monotonic_ns':100+seq});offset+=len(data)
    (source/'trace.bin').write_bytes(b''.join(blocks))
    (source/'chunks.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in refs),encoding='utf-8')
    manifest=json.loads((source/'manifest.json').read_text(encoding='utf-8'))
    manifest.update(status='failed' if failed else 'complete',first_error={'code':'source_eof'} if failed else None)
    for ref in manifest['files']:
        data=(source/ref['file']).read_bytes();ref.update(bytes=len(data),sha256=hashlib.sha256(data).hexdigest())
    (source/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    return source


class V3MainIntegrationTests(unittest.TestCase):
    def analyze(self,**kw):
        temporary=tempfile.TemporaryDirectory(dir=ROOT/'docs-local');self.addCleanup(temporary.cleanup)
        root=Path(temporary.name);source=capture(root,**kw)
        before={p.name:p.read_bytes() for p in source.iterdir()}
        result=analyzer.analyze_trace(source,root/'output')
        self.assertEqual(before,{p.name:p.read_bytes() for p in source.iterdir()})
        self.assertEqual(result['analysis_status'],'partial_unsupported')
        self.assertFalse(result['attribution']['app_metrics_eligible'])
        self.assertEqual(result['attribution']['attribution_counts']['direct_process'],0)
        self.assertEqual(result['decoder']['decoded_events'],2)
        return root,source,result

    def test_actual_main_parses_approved_metadata_and_keeps_legacy_status(self):
        root,source,result=self.analyze()
        self.assertEqual(result['embedded_metadata']['reader_integrity']['status'],'matched')
        metadata=result['embedded_metadata']['results'][0]['result']
        self.assertEqual(metadata['status'],'metadata_parsed');self.assertEqual(metadata['timebase']['numer'],9)
        self.assertEqual(metadata['timebase']['denom'],2)
        self.assertIsNone(metadata['boot_identity']['value'])
        coverage=result['format_coverage_v2']
        self.assertEqual(coverage['integration_stage'],'integrated_offline_main_analyzer')
        self.assertEqual(coverage['coverage_status'],'primary_v2_and_observed_v3_metadata_only')
        self.assertFalse(coverage['generic_v3_event_support']);self.assertFalse(coverage['source_domain_certified'])
        self.assertEqual(result['attribution']['attribution_counts']['unknown'],2)

    def test_failed_capture_does_not_become_successful_after_metadata_parse(self):
        root,source,result=self.analyze(failed=True)
        self.assertEqual(result['source_capture_status'],'failed')
        self.assertEqual(result['source_capture_first_error']['code'],'source_eof')
        self.assertFalse(result['format_coverage_v2']['capture_window_complete'])

    def test_bad_reader_sha_is_not_executed_or_promoted(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            root=Path(d);source=capture(root);marker=root/'executed';fake=root/'reader.py'
            fake.write_text('raise RuntimeError("unapproved code must not execute")',encoding='utf-8')
            with patch.object(analyzer,'V3_READER_PATH',fake):result=analyzer.analyze_trace(source,root/'out')
            self.assertEqual(result['embedded_metadata']['reader_integrity']['status'],'mismatch')
            self.assertEqual(result['format_coverage_v2']['embedded_streams'][0]['metadata_status'],'quarantined_reader_digest_mismatch')
            self.assertIsNone(result['format_coverage_v2']['embedded_streams'][0]['event_payloads_present'])

    def test_cached_reader_objects_are_not_used_and_previous_cache_is_restored(self):
        fake=types.ModuleType('fake')
        fake.parse_v3_metadata=lambda *a,**k:(_ for _ in ()).throw(AssertionError('stale cache used'))
        with patch.dict(sys.modules,{'perfcollectios.frame_trace_v3_metadata':fake,'perfcollectios._approved_frame_v3_metadata':fake}):
            self.analyze()
            self.assertIs(sys.modules['perfcollectios._approved_frame_v3_metadata'],fake)

    def test_unknown_tail_lengths_in_real_main_stay_unsupported(self):
        for length in (0,15,17,80):
            root,source,result=self.analyze(tail_length=length)
            row=result['format_coverage_v2']['embedded_streams'][0]
            self.assertEqual(row['metadata_status'],'unsupported');self.assertIsNone(row['event_payloads_present'])
            self.assertEqual(result['embedded_metadata']['results'][0]['result']['status'],'unsupported')

    def test_unknown_layout_is_structured_not_silently_skipped(self):
        root,source,result=self.analyze(config_tag=0x8007)
        self.assertEqual(result['embedded_metadata']['results'][0]['result']['status'],'unsupported')
        self.assertEqual(result['format_coverage_v2']['coverage_status'],'partial_unsupported')

    def test_input_and_aggregate_output_budget_cannot_upgrade_coverage(self):
        for name,value in (('V3_INPUT_BYTES',8),('V3_TOTAL_OUTPUT_BYTES',2048)):
            with patch.object(analyzer,name,value):root,source,result=self.analyze()
            row=result['embedded_metadata']['results'][0]['result']
            self.assertEqual(row['status'],'budget_exceeded');self.assertFalse(row['complete_for_observed_layout'])
            self.assertEqual(result['format_coverage_v2']['coverage_status'],'partial_unsupported')

    def test_parent_chunk_range_and_sha_are_rechecked(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            root=Path(d);source=capture(root);result=analyzer.analyze_trace(source,root/'initial')
            refs=analyzer._chunks(source/'chunks.jsonl');descriptors=result['reassembly']['unsupported_embedded_streams']
            for change in ('range','sha','file'):
                import copy
                bad=copy.deepcopy(descriptors)
                if change=='range':bad[0]['raw']['offset']=0
                elif change=='sha':bad[0]['raw']['chunk_sha256']='e'*64
                else:
                    path=source/'trace.bin';raw=bytearray(path.read_bytes());raw[-1]^=1;path.write_bytes(raw)
                report=analyzer._analyze_embedded_metadata(source,refs,bad)
                self.assertEqual(report['results'][0]['result']['failure_code'],'integrity_error')

    def test_post_analysis_input_change_invalidates_report_and_raw_refs(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
            root=Path(d);source=capture(root);original=analyzer._analyze_embedded_metadata
            def changed(*args):
                result=original(*args);path=source/'trace.bin';path.write_bytes(path.read_bytes()+b'changed');return result
            with patch.object(analyzer,'_analyze_embedded_metadata',side_effect=changed):
                with self.assertRaises(analyzer.TraceDecodeError):analyzer.analyze_trace(source,root/'out')
            report=json.loads((root/'out/analysis.json').read_text(encoding='utf-8'))
            self.assertFalse(report['input_files_unchanged']);self.assertEqual(report['analysis_status'],'error')
            self.assertEqual(report['format_coverage_v2']['coverage_status'],'partial_unsupported')

    def test_output_quota_preserves_final_input_integrity_and_first_error(self):
        for mutate in (False,True):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory(dir=ROOT/'docs-local') as d:
                root=Path(d);source=capture(root);original=analyzer._analyze_embedded_metadata
                def changed(*args):
                    result=original(*args)
                    if mutate:
                        path=source/'trace.bin';path.write_bytes(path.read_bytes()+b'changed')
                    return result
                with patch.object(analyzer,'_analyze_embedded_metadata',side_effect=changed), \
                        patch.object(analyzer,'MAX_OUTPUT_BYTES',4096):
                    with self.assertRaises(analyzer.TraceDecodeError) as caught:
                        analyzer.analyze_trace(source,root/'out')
                raw=(root/'out/analysis.json').read_bytes();report=json.loads(raw)
                expected='integrity_error' if mutate else 'budget_exceeded'
                self.assertEqual(caught.exception.as_dict()['code'],expected)
                self.assertEqual(report['error']['code'],expected)
                self.assertIs(report['input_files_unchanged'],not mutate)
                self.assertEqual(report['input_integrity_recheck']['changed_files'],['trace.bin'] if mutate else [])
                self.assertIn('Output byte quota exceeded',report['derived_summary_omitted'])
                self.assertNotIn('source evidence untouched',report['derived_summary_omitted'])
                self.assertLessEqual(len(raw),4096)
                self.assertFalse(report['attribution']['app_metrics_eligible'])

    def test_unexpected_reader_runtime_error_is_structured_and_not_promoted(self):
        original=analyzer.json.dumps
        def fail_metadata(value,*args,**kwargs):
            if isinstance(value,dict) and value.get('schema')=='perfcollectios-frame-v3-metadata-v1' \
                    and value.get('status')=='metadata_parsed':raise RuntimeError('Synthetic reader runtime failure')
            return original(value,*args,**kwargs)
        with patch.object(analyzer.json,'dumps',side_effect=fail_metadata):root,source,result=self.analyze()
        metadata=result['embedded_metadata']['results'][0]['result']
        self.assertEqual(metadata['status'],'malformed');self.assertEqual(metadata['error_type'],'RuntimeError')
        self.assertEqual(result['format_coverage_v2']['coverage_status'],'partial_unsupported')


if __name__=='__main__':unittest.main()
