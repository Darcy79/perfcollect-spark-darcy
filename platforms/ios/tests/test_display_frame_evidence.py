"""Display field evidence gates; synthetic arithmetic never certifies an ABI."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from perfcollectios import display_frame_evidence as m

ROOT=Path(__file__).resolve().parents[1]
SOURCE=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')


def frame_args():
    return [{'type':'uint64','value':1000},{'type':'uint64-hex-lowercase','value':0},
        {'type':'uint64-hex-lowercase','value':0},{'type':'data','value':''}]+[
        {'type':'uint64','value':value} for value in (100,20,30,900,40)]


def sample_args(seed=10):
    return [{'type':'uint64-hex-lowercase','value':65},{'type':'fixed-decimal','value':1.25},
        {'type':'uint64-hex-lowercase','value':seed},{'type':'uint64','value':0}]+[
        {'type':'uint64','value':v} for v in (65,117,178,100,18,100)]


def row(name='FrameUpdate',*,pid=70,scope=b'Process\0',clock=100,hi=9,lo=7,seed=10,path=b'/usr/libexec/backboardd\0'):
    subsystem,category,_=m.SYMBOLS[name]
    return SimpleNamespace(process=pid,thread=1,name=name,subsystem=subsystem,category=category,event_type='Event',
        format_string=m.FRAME_FORMAT if name=='FrameUpdate' else m.SAMPLE_FORMAT,
        message=frame_args() if name=='FrameUpdate' else sample_args(seed),
        identifier=((hi<<32)|lo).to_bytes(8,'little') if name=='FrameUpdate' else b'\x01\0\0\0',
        scope=scope,time=clock.to_bytes(8,'little'),process_image_path=path,
        sender_image_path='/System/Library/Frameworks/QuartzCore.framework/QuartzCore')


def native(pid=70):return {'process':(pid.to_bytes(2,'little'),b'TODO\0'),'thread':(b'\x01',)}


REF={'file':'payloads.bin','seq':1,'offset':0,'length':7,'sha256':hashlib.sha256(b'fixture').hexdigest()}


def item(value,order=1):return m.record(value,native(value.process),REF,order,order,value.message,m.PROFILE,m.Limits())


def fixture(root):
    source=root/'input';source.mkdir();(source/'payloads.bin').write_bytes(b'fixture')
    index=m.encoded({'seq':1,'kind':'data','raw_ref':dict(REF)})
    (source/'payloads.jsonl').write_bytes(index);(source/'events.jsonl').write_bytes(b'')
    manifest={'status':'failed','capture_status':'completed','derivation_status':'failed',
        'counts':{'rows':0,'emitted_rows':0},'error':{'code':'budget_exceeded'},
        'durability':{'schema':'activity-durability-v2','confirmed_source_messages':1,
            'confirmed_index_bytes':len(index),'confirmed_DATA_bytes':7,'confirmed_event_bytes':0}}
    (source/'manifest.json').write_bytes(m.encoded(manifest));return source


@contextmanager
def fake_reader(rows,second_rows=None):
    original=m.reviewed_reader
    with original() as reader:
        number=[0]
        class Parser:
            def __init__(self,limits):self.tap=SimpleNamespace(_carry=b'');self.number=number[0];number[0]+=1
            def feed(self,payload):
                for value in (second_rows if second_rows is not None and self.number else rows):
                    yield value,native(value.process)
        @contextmanager
        def provide():yield reader
        with patch.object(reader,'_SDKReplayParser',Parser),patch.object(m,'reviewed_reader',provide), \
             patch('pymobiledevice3.services.dvt.instruments.activity_trace_tap.decode_message_arguments',side_effect=lambda v:v):
            yield


class DisplayFieldTests(unittest.TestCase):
    def test_default_describe_has_no_sdk_import(self):
        code="import sys;from perfcollectios.display_frame_evidence import describe;describe();assert not any(x.startswith('pymobiledevice3') for x in sys.modules)"
        result=subprocess.run([sys.executable,'-B','-c',code],capture_output=True,text=True,cwd=ROOT)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(m.describe()['generator_time_conversion'],'unsupported_no_verified_generator_ABI')

    def test_cli_default_is_describe(self):
        result=subprocess.run([sys.executable,'-B',str(ROOT/'tools/analyze_display_frame_evidence.py')],capture_output=True,text=True,cwd=ROOT)
        self.assertEqual(result.returncode,0,result.stderr);self.assertFalse(json.loads(result.stdout)['device_operations'])

    def test_identifier_four_eight_nine_bytes_are_preserved(self):
        for size in (4,8,9):
            raw=bytes(range(size));value=m.identifier_view(raw)
            self.assertEqual(value['raw']['hex'],raw.hex());self.assertEqual(value['raw']['length'],size)
            self.assertEqual('halves' in value,size==8)
        nine=m.identifier_view(bytes.fromhex('00f730977604f98c00'))
        self.assertEqual(nine['packed_u64_status'],'unsupported_width_or_type')

    def test_uint_boundaries_signed_views_and_sentinels_are_only_math(self):
        for value in (0,(1<<31)-1,1<<31,(1<<32)-1,1<<32,(1<<64)-1):
            view=m.halves(value);self.assertEqual(view['lo32']+(view['hi32']<<32),value)
            self.assertIn('no_order_unit_or_sentinel_ABI',view['meaning'])
        self.assertEqual(m.halves(0xffffffff)['lo_signed_i32_math'],-1)
        for invalid in (-1,1<<64,True):
            with self.assertRaises(m.AnalysisError):m.halves(invalid)

    def test_exact_observed_format_extracts_all_fields_without_times(self):
        value=m.decode_fields('FrameUpdate',m.FRAME_FORMAT,frame_args())
        self.assertEqual(tuple(value['named']),m.FRAME_FIELDS)
        self.assertIsNone(value['derived_times']);self.assertEqual(value['time_units'],'unknown')
        self.assertFalse(value['generator_abi_verified']);self.assertFalse(value['presentation_verified'])

    def test_unknown_generator_or_version_stays_unsupported(self):
        for fmt,profile in ((m.FRAME_FORMAT.replace('begin_end_32b','begin_end_99b'),m.PROFILE),(m.FRAME_FORMAT,'unknown-build')):
            result=m.decode_fields('FrameUpdate',fmt,frame_args(),profile)
            self.assertEqual(result['named'],{});self.assertIsNone(result['derived_times'])

    def test_count_type_width_conflicts_do_not_shift_fields(self):
        self.assertEqual(m.decode_fields('FrameUpdate',m.FRAME_FORMAT,frame_args()[:-1])['named'],{})
        args=frame_args();args[6]['value']=1<<32
        self.assertEqual(m.decode_fields('FrameUpdate',m.FRAME_FORMAT,args)['status'],'format_width_conflict')
        args=frame_args();args[0]['value']=True
        self.assertEqual(m.decode_fields('FrameUpdate',m.FRAME_FORMAT,args)['named'],{})

    def test_sample_c_values_are_preserved_and_d_is_not_dropped(self):
        value=m.decode_fields('ImageQueueSample',m.SAMPLE_FORMAT,sample_args())
        self.assertEqual(value['named']['sample0State']['value'],117)
        self.assertEqual(value['named']['sample1State']['value'],100)
        self.assertNotIn('dropped',json.dumps(value));self.assertIsNone(value['derived_times'])

    def test_contributors_are_raw_data_not_pid_list(self):
        args=frame_args();args[3]['value']='46000000'
        value=m.decode_fields('FrameUpdate',m.FRAME_FORMAT,args)
        self.assertEqual(value['named']['contributors']['value'],'46000000')
        self.assertIn('never_App_PID_list',value['contributors_interpretation'])

    def test_pid_does_not_name_render_server(self):
        value=item(row(path=b'/App/unrelated\0'))
        self.assertEqual(value['identity']['process_image_path_observation'],'/App/unrelated')
        self.assertEqual(value['identity']['App_owner'],'unknown')
        self.assertNotIn('render_server',json.dumps(value))

    def test_relations_preserve_modular_wrap_without_certifying_half_order(self):
        relation=m.Relations(m.Limits());relation.add(item(row('ImageQueueSample',seed=0xffffffff),1))
        relation.add(item(row(hi=0),2));report=relation.report()
        self.assertEqual(report['counts']['hi32_preceding_sample_plus_one_mod32'],1)
        self.assertFalse(report['association_verified']);self.assertEqual(report['frame_id_half_order'],'unknown')

    def test_pid_scope_and_image_domains_do_not_cross_pair(self):
        for value in (row(pid=71),row(scope=b'Other\0'),row(path=b'/Other/image\0')):
            relation=m.Relations(m.Limits());relation.add(item(row('ImageQueueSample'),1));relation.add(item(value,2))
            self.assertEqual(relation.report()['counts']['no_preceding_sample'],1)

    def test_missing_scope_or_native_process_does_not_create_relation(self):
        relation=m.Relations(m.Limits());value=item(row(scope=None))
        relation.add(value)
        self.assertEqual(relation.report()['counts']['insufficient_emitter_identity_for_relation'],1)

    def test_duplicate_reused_identifier_and_decreasing_native_counter_visible(self):
        relation=m.Relations(m.Limits());first=item(row(clock=100),1)
        relation.add(first);relation.add(first);relation.add(item(row(clock=99),2))
        counts=relation.report()['counts']
        self.assertEqual(counts['duplicate_record_observations'],1)
        self.assertEqual(counts['reused_FrameUpdate_identifier_observations'],2)
        self.assertEqual(counts['nonmonotonic_native_integer_observations'],1)

    def test_missing_seed_negative_examples_are_retained(self):
        relation=m.Relations(m.Limits());relation.add(item(row('ImageQueueSample'),1));relation.add(item(row(hi=999),2))
        report=relation.report();self.assertGreater(len(report['negative_or_missing_examples']),0)
        self.assertEqual(report['counts']['hi32_preceding_sample_other'],1)

    def test_event_and_emitter_budgets_report_omissions(self):
        relation=m.Relations(m.Limits(events=1));relation.add(item(row(),1));relation.add(item(row(),2))
        self.assertEqual(relation.report()['omitted_events'],1)
        relation=m.Relations(m.Limits(emitters=1));relation.add(item(row(),1));relation.add(item(row(pid=71),2))
        self.assertEqual(relation.report()['omitted_emitter_rows'],1)

    def test_reader_digest_checked_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'bad.py';path.write_text("raise AssertionError('must not execute')")
            with patch.object(m,'READER_PATH',path),self.assertRaises(m.AnalysisError):
                with m.reviewed_reader():pass

    def test_reader_cache_is_not_trusted_and_restored(self):
        marker=SimpleNamespace(unsafe=True);name='perfcollectios._display_reviewed_activity_reader'
        with patch.dict(sys.modules,{name:marker}):
            with m.reviewed_reader() as reader:self.assertIsNot(reader,marker)
            self.assertIs(sys.modules[name],marker)

    def test_oversized_reader_and_profile_fail_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);path=root/'large.py';path.write_bytes(b'x'*(256*1024+1))
            with patch.object(m,'READER_PATH',path),self.assertRaises(m.AnalysisError):
                with m.reviewed_reader():pass
            with self.assertRaises(ValueError):m.analyze(root/'absent',root/'output',profile='x'*129)
            self.assertFalse((root/'output').exists())

    def test_fixture_summary_and_source_status_remain_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root);before=m.hashes(source)
            with fake_reader([row('ImageQueueSample'),row()]):result=m.analyze(source,root/'output')
            self.assertEqual(result['analysis_status'],'completed');self.assertEqual(result['source_capture_status'],'completed')
            self.assertEqual(result['original_derivation_status'],'failed');self.assertEqual(m.hashes(source),before)
            self.assertEqual(result['counts']['FrameUpdate'],1)

    def test_wrong_sha_and_out_of_bounds_references_fail(self):
        for mode in ('sha','length'):
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp);source=fixture(root)
                index=json.loads((source/'payloads.jsonl').read_text())
                index['raw_ref']['sha256']='0'*64
                if mode=='length':index['raw_ref']['length']=8
                raw=m.encoded(index);(source/'payloads.jsonl').write_bytes(raw)
                manifest=json.loads((source/'manifest.json').read_text());manifest['durability']['confirmed_index_bytes']=len(raw)
                (source/'manifest.json').write_bytes(m.encoded(manifest))
                with fake_reader([row()]):result=m.analyze(source,root/'output')
                self.assertEqual(result['analysis_status'],'error');self.assertFalse(result['actual_presentation_verified'])

    def test_final_input_recheck_detects_mutation(self):
        original=m.record
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            def changed(*args,**kwargs):
                result=original(*args,**kwargs);(source/'payloads.bin').write_bytes(b'changed');return result
            with fake_reader([row()]),patch.object(m,'record',side_effect=changed):result=m.analyze(source,root/'output')
            self.assertFalse(result['source_files_unchanged']);self.assertEqual(result['error']['code'],'integrity_error')

    def test_second_pass_changed_row_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_reader([row()],second_rows=[row(lo=8)]):result=m.analyze(source,root/'output')
            self.assertEqual(result['error']['code'],'row_replay_mismatch')

    def test_summary_reserve_survives_output_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_reader([row('ImageQueueSample'),row()]):
                result=m.analyze(source,root/'output',limits=m.Limits(output_bytes=4096,reserve_bytes=4096))
            self.assertEqual(result['analysis_status'],'partial_output_budget')
            self.assertEqual(result['ledger']['rows'],0);self.assertEqual(result['ledger']['omitted_events'],2)
            self.assertLessEqual(sum(x.stat().st_size for x in (root/'output').iterdir()),4096)
            self.assertEqual(result['app_fps'],'not_proven')

    def test_scan_quota_is_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_reader([row(),row()]):result=m.analyze(source,root/'output',limits=m.Limits(scan_rows=1))
            self.assertEqual(result['analysis_status'],'partial_scan_budget');self.assertTrue(result['passes'][0]['partial_scan'])

    def test_existing_output_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root);output=root/'output';output.mkdir();(output/'marker').write_bytes(b'keep')
            with self.assertRaises(ValueError):m.analyze(source,output)
            self.assertEqual((output/'marker').read_bytes(),b'keep')

    def test_actual_595_records_and_every_written_reference_are_verified_without_connect(self):
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
        from pymobiledevice3.services.dvt.instruments.tap import Tap
        original=ActivityTraceTap.__init__;providers=[]
        def construct(tap,provider,*args,**kwargs):providers.append(provider);return original(tap,provider,*args,**kwargs)
        before=m.hashes(SOURCE)
        with tempfile.TemporaryDirectory() as temp,patch.object(ActivityTraceTap,'__init__',construct), \
             patch.object(Tap,'_service_ref',side_effect=AssertionError('No device service calls')) as service:
            output=Path(temp)/'output';result=m.analyze(SOURCE,output);service.assert_not_called()
            self.assertTrue(providers);self.assertTrue(all(p is None for p in providers))
            self.assertEqual(result['analysis_status'],'completed');self.assertEqual(result['counts']['FrameUpdate'],595)
            self.assertEqual(result['counts']['ImageQueueSample'],595)
            self.assertEqual([p['decoded_rows'] for p in result['passes']],[23879,23879])
            self.assertEqual(result['relations']['counts']['hi32_preceding_sample_minus_one_mod32'],595)
            self.assertEqual(result['relations']['counts']['hi32_has_equal_seed_anywhere_same_emitter'],594)
            self.assertEqual(result['relations']['emitters'][0]['process_image_path_observation'],'/usr/libexec/backboardd')
            self.assertTrue(any(s['identifier']['raw']['length']==9 for s in result['identifier_width_samples']))
            self.assertFalse(result['actual_presentation_verified']);self.assertEqual(result['app_fps'],'not_proven')
            self.assertEqual(result['original_derivation_status'],'failed')
            self.assertLessEqual(sum(p.stat().st_size for p in output.iterdir()),8*1024**2)
            with (SOURCE/'payloads.bin').open('rb') as binary:
                for line in (output/'events.jsonl').read_text().splitlines():
                    event=json.loads(line);ref=event['payload_ref'];binary.seek(ref['offset']);data=binary.read(ref['length'])
                    self.assertEqual(hashlib.sha256(data).hexdigest(),ref['sha256'])
        self.assertEqual(m.hashes(SOURCE),before)


if __name__=='__main__':unittest.main()
