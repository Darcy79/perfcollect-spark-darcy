import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src')]
from perfcollectios.frame_trace_coverage import prepare_format_coverage,CoverageContractError,embedded_source_ref

APPROVED='a'*64


def fixture(tail_length=16):
    # Synthetic report contract fixture, not a parsed V3 blob or device result.
    root_end=104+tail_length;total=root_end+36
    ref={'file':'trace.bin','offset':701,'length':total,'sha256':'c'*64,'chunk_seq':4,'chunk_sha256':'b'*64}
    specs=[(0x55aa0300,1,0,root_end-16,0,None,[56,88]),
           (0x8c00,0x80001,56,10,6,0,[]),(0x8c01,0,88,tail_length,0,0,[]),
           (0x8006,0x40001,root_end,20,0,None,[])]
    tags=[]
    for tag,sub,local,body,pad,parent,children in specs:
        tags.append({'tag_hex':hex(tag),'subtag_hex':hex(sub),'local_offset':local,'header_length':16,
            'body_length':body,'padding':pad,'parent_local_offset':parent,'child_local_offsets':children,
            'physical_ref':{'file':'trace.bin','offset':701+local,'length':16+body,'sha256':'d'*64,'chunk_seq':4}})
    result={'schema':'perfcollectios-frame-v3-metadata-v1','status':'metadata_parsed',
        'scope':'observed_metadata_layout_only','generic_v3_event_support':False,'events_decoded':0,
        'event_payloads_present':False,'complete_for_observed_layout':True,'unknown_tags':[],
        'raw_ref':copy.deepcopy(ref),'tags':tags}
    descriptor={'format':'v3','raw':ref}
    wrapper={'source_ref':copy.deepcopy(ref),'reader_source_sha256':APPROVED,'result':result}
    return descriptor,wrapper


def call(descriptor,wrapper,**kwargs):
    return prepare_format_coverage({'status':'complete','decoded_events':119193},[descriptor],
        metadata_results=[wrapper],**kwargs)


class CoveragePreparationTests(unittest.TestCase):
    def test_existing_reassembly_descriptor_digest_location_is_normalized(self):
        desc,report=fixture();digest=desc['raw'].pop('sha256');desc.update(sha256=digest,bytes=desc['raw']['length'])
        original=copy.deepcopy(desc)
        self.assertEqual(embedded_source_ref(desc),report['source_ref'])
        self.assertEqual(call(desc,report)['embedded_streams'][0]['metadata_status'],'quarantined_pending_reader_review')
        self.assertEqual(desc,original)
        desc['raw']['sha256']='e'*64
        with self.assertRaises(CoverageContractError):embedded_source_ref(desc)

    def test_default_quarantines_even_claimed_complete_metadata(self):
        for size in (16,80):
            desc,report=fixture(size);row=call(desc,report)['embedded_streams'][0]
            self.assertEqual(row['metadata_status'],'quarantined_pending_reader_review')
            self.assertIsNone(row['event_payloads_present'])
            self.assertFalse(row['complete_for_observed_metadata_layout'])

    def test_explicit_review_allows_only_limited_metadata_coverage(self):
        desc,report=fixture();result=call(desc,report,reviewed_reader_sha256=APPROVED)
        self.assertEqual(result['coverage_status'],'primary_v2_and_observed_v3_metadata_only')
        self.assertFalse(result['generic_v3_event_support']);self.assertFalse(result['app_metrics_eligible'])
        self.assertFalse(result['source_domain_certified']);self.assertFalse(result['process_identity_certified'])

    def test_unknown_tail_lengths_cannot_assert_absence_of_events(self):
        for size in (0,15,17,80):
            desc,report=fixture(size)
            row=call(desc,report,reviewed_reader_sha256=APPROVED)['embedded_streams'][0]
            self.assertEqual(row['metadata_status'],'unsupported_report_contract')
            self.assertIsNone(row['event_payloads_present'])

    def test_capture_failure_is_independent_of_metadata_and_primary_success(self):
        desc,report=fixture()
        result=call(desc,report,reviewed_reader_sha256=APPROVED,capture_status='failed')
        self.assertEqual(result['source_capture_status'],'failed');self.assertFalse(result['capture_window_complete'])
        self.assertEqual(result['primary_v2_events']['status'],'complete')

    def test_reader_digest_mismatch_does_not_consume_result(self):
        desc,report=fixture();report['reader_source_sha256']='e'*64
        row=call(desc,report,reviewed_reader_sha256=APPROVED)['embedded_streams'][0]
        self.assertEqual(row['metadata_status'],'quarantined_reader_digest_mismatch')
        self.assertIsNone(row['event_payloads_present'])

    def test_source_result_reference_mismatch_and_unknown_tags_fail_contract(self):
        for mutate in ('ref','tags'):
            desc,report=fixture()
            if mutate=='ref':report['result']['raw_ref']['offset']+=1
            else:report['result']['tags'][2]['tag_hex']='0x8c09'
            row=call(desc,report,reviewed_reader_sha256=APPROVED)['embedded_streams'][0]
            self.assertEqual(row['metadata_status'],'unsupported_report_contract')

    def test_invalid_completeness_and_generic_claims_are_not_promoted(self):
        for fields in ({'scope':'generic'},{'events_decoded':False},{'events_decoded':1},
                       {'event_payloads_present':True},{'complete_for_observed_layout':False},
                       {'generic_v3_event_support':True},{'unknown_tags':['0x99']}):
            desc,report=fixture();report['result'].update(fields)
            result=call(desc,report,reviewed_reader_sha256=APPROVED)
            self.assertEqual(result['coverage_status'],'partial_unsupported')

    def test_missing_unknown_and_error_results_retain_unknown_event_coverage(self):
        for status in ('unsupported','malformed','budget_exceeded','future_status'):
            desc,report=fixture();report['result']={'schema':'perfcollectios-frame-v3-metadata-v1','status':status}
            row=call(desc,report,reviewed_reader_sha256=APPROVED)['embedded_streams'][0]
            self.assertIsNone(row['event_payloads_present'])
        desc,_=fixture()
        result=prepare_format_coverage({'status':'complete','decoded_events':1},[desc],reviewed_reader_sha256=APPROVED)
        self.assertEqual(result['embedded_streams'][0]['metadata_status'],'not_analyzed')

    def test_physical_range_parent_bool_and_wrong_padding_are_rejected(self):
        for kind in ('physical','parent','padding','children'):
            desc,report=fixture();tags=report['result']['tags']
            if kind=='physical':tags[2]['physical_ref']['length']+=1
            elif kind=='parent':tags[2]['parent_local_offset']=False
            elif kind=='padding':tags[1]['padding']=0
            else:tags[0]['child_local_offsets']=[56.0,88.0]
            result=call(desc,report,reviewed_reader_sha256=APPROVED)
            self.assertEqual(result['embedded_streams'][0]['metadata_status'],'unsupported_report_contract')

    def test_duplicate_or_unmatched_results_and_input_budgets(self):
        desc,report=fixture();primary={'status':'complete','decoded_events':1}
        for embedded,results in (([desc,desc],[]),([desc],[report,report]),([],[report]),([desc]*33,[])):
            with self.assertRaises(CoverageContractError):prepare_format_coverage(primary,embedded,metadata_results=results)
        with self.assertRaises(CoverageContractError):prepare_format_coverage({'status':'complete','decoded_events':True},[])
        with self.assertRaises(CoverageContractError):call(desc,report,reviewed_reader_sha256='invalid')

    def test_inputs_unchanged_and_private_metadata_not_forwarded(self):
        desc,report=fixture();report['result']['boot_identity']={'value':'private_uuid'}
        report['result']['app_metrics_eligible']=True;original=copy.deepcopy((desc,report))
        result=call(desc,report,reviewed_reader_sha256=APPROVED)
        self.assertEqual((desc,report),original);self.assertNotIn('private_uuid',json.dumps(result))
        self.assertFalse(result['app_metrics_eligible'])

    def test_primary_only_and_unknown_embedded_format_do_not_claim_generic_coverage(self):
        result=prepare_format_coverage({'status':'complete','decoded_events':1},[],capture_status='complete')
        self.assertEqual(result['coverage_status'],'primary_v2_only');self.assertFalse(result['generic_v3_event_support'])
        desc,report=fixture();desc['format']='unknown'
        self.assertEqual(call(desc,report)['embedded_streams'][0]['metadata_status'],'unsupported')

    def test_import_does_not_import_kimi_reader_or_device_sdk(self):
        code='import sys;sys.path.insert(0,"src");import perfcollectios.frame_trace_coverage;assert "perfcollectios.frame_trace_v3_metadata" not in sys.modules;assert not any(s.startswith("pymobiledevice3") for s in sys.modules)'
        result=subprocess.run([sys.executable,'-c',code],cwd=ROOT,capture_output=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))


if __name__=='__main__':unittest.main()
