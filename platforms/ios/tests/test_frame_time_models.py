"""Independent raw replay plus finite time-model/clock/namespace controls."""
from contextlib import contextmanager
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from perfcollectios import frame_time_models as m

ROOT=Path(__file__).resolve().parents[1]
SOURCE=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')
REF={'file':'payloads.bin','seq':2,'offset':0,'length':7,'sha256':hashlib.sha256(b'fixture').hexdigest()}


def obs(kind='FrameUpdate',order=2,*,base=100,lifetime=20,previous=90,sampling=10.0,pid=70,scope='Process',path='/usr/libexec/backboardd',tb=m.Timebase(1000000000,4),tick=100):
    fields={'base_mct':base,'FrameLifetimeInterval':lifetime,'FramePrevious':previous,'FrameRender':3,
            'FrameProcess':(2<<32)|7,'FrameReady':6,'args1':0,'args2':30,'contributors':''}
    if kind=='ImageQueueSample':fields={'serverSamplingTime':sampling,'updateSeed':1}
    return {'kind':kind,'row_order':order,'row_in_payload':order,'payload_ref':dict(REF),
        'emitter':{'pid':pid,'path':path,'scope_hex':scope,'process_instance':'unknown'},
        'raw_time':{'hex':tick.to_bytes(8,'little').hex()},'native_tick':tick,'fields':fields,
        'timebase':tb.json() if tb else None}


def fixture(root,mapping=True):
    source=root/'source';source.mkdir();(source/'payloads.bin').write_bytes(b'fixture');(source/'events.jsonl').write_bytes(b'')
    entries=[]
    if mapping:entries.append({'seq':1,'kind':'plist','identity':'decoded_only_no_DTX_raw_ref','raw_ref':None,
        'time_mapping':{'numerator':125,'denominator':3,'mach_continuous':0,'since1970':0}})
    ref=dict(REF);ref['seq']=len(entries)+1
    entries.append({'seq':ref['seq'],'kind':'data','raw_ref':ref})
    index=b''.join(m.encode(e) for e in entries);(source/'payloads.jsonl').write_bytes(index)
    manifest={'status':'failed','capture_status':'completed','derivation_status':'failed','error':{'code':'budget_exceeded'},
        'counts':{'rows':0,'emitted_rows':0},'durability':{'schema':'activity-durability-v2',
            'confirmed_source_messages':len(entries),'confirmed_index_bytes':len(index),'confirmed_DATA_bytes':7,'confirmed_event_bytes':0}}
    (source/'manifest.json').write_bytes(m.encode(manifest));return source


def sdk_row(display,*,base=100,life=20,previous=90,pid=70,kind='FrameUpdate'):
    triple=display.SYMBOLS[kind]
    args=[{'type':'uint64','value':base},{'type':'uint64','value':0},{'type':'uint64','value':30},
          {'type':'data','value':''}]+[{'type':'uint64','value':v} for v in (life,3,6,previous,(2<<32)|7)]
    return SimpleNamespace(process=pid,thread=1,name=kind,subsystem=triple[0],category=triple[1],
        format_string=display.FRAME_FORMAT,message=args,time=(base+100).to_bytes(8,'little'),identifier=b'12345678',
        scope=b'Process\0',process_image_path=b'/usr/libexec/backboardd\0',sender_image_path='QuartzCore')


@contextmanager
def fake_raw(rows_spec):
    original=m.field_decoder
    with original() as display,display.reviewed_reader() as reader:
        rows=[sdk_row(display,**spec) for spec in rows_spec]
        class Parser:
            def __init__(self,limits):self.tap=SimpleNamespace(_carry=b'')
            def feed(self,payload):
                for row in rows:yield row,{'process':(row.process.to_bytes(2,'little'),b'TODO\0'),'thread':(b'1',)}
        @contextmanager
        def decoder():yield display
        @contextmanager
        def provide():yield reader
        with patch.object(m,'field_decoder',decoder),patch.object(display,'reviewed_reader',provide), \
             patch.object(reader,'_SDKReplayParser',Parser), \
             patch('pymobiledevice3.services.dvt.instruments.activity_trace_tap.decode_message_arguments',side_effect=lambda v:v):
            yield display


class FrameTimeTests(unittest.TestCase):
    def test_describe_imports_no_sdk_and_cli_defaults_safe(self):
        code="import sys;from perfcollectios.frame_time_models import describe;describe();assert not any(n.startswith('pymobiledevice3') for n in sys.modules)"
        run=subprocess.run([sys.executable,'-B','-c',code],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr)
        run=subprocess.run([sys.executable,'-B',str(ROOT/'tools/analyze_frame_time_models.py')],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr);self.assertFalse(json.loads(run.stdout)['device_operations'])

    def test_split_signed_unsigned_boundaries_are_not_sentinels(self):
        for value in (0,0x7fffffff,0x80000000,0xffffffff,1<<32,(1<<64)-1):
            lo,hi=m.split(value);self.assertEqual(value,lo+(hi<<32))
        self.assertEqual(m.split(0xffffffff,True),(-1,0))
        for bad in (-1,True,1<<64):
            with self.assertRaises(ValueError):m.split(bad)

    def test_arbitrary_ratio_is_exact_and_not_hardcoded(self):
        self.assertEqual(m.Timebase(7,3).ticks_to_seconds(3),Fraction(7,10**9))
        start,end=m.interval(10,'hi_start_lo_end',False,'nanoseconds',m.Timebase(7,3))
        self.assertEqual(start,0);self.assertEqual(end,Fraction(30,7))
        for numerator,denominator in ((0,3),(1,0),(True,1),(1<<32,1)):
            with self.assertRaises(ValueError):m.Timebase(numerator,denominator)

    def test_unknown_timebase_is_not_converted(self):
        self.assertIsNone(m.interval(10,'hi_start_lo_end',False,'nanoseconds',None))
        result=m.model_table([obs(tb=None)],None)
        self.assertEqual(sum(v['status']=='unknown_timebase_not_evaluated' for v in result['models']),8)
        self.assertIsNone(result['selected_model'])

    def test_primary_adjacent_relation_boundary_and_unique_indices(self):
        frames=[obs(order=1),obs(order=2,base=130,lifetime=30,previous=120),obs(order=3,base=200,previous=160)]
        counts,pairs=m.pair_constraints(frames)
        self.assertEqual(counts['adjacent_exact_matches'],2);self.assertEqual(counts['unique_index_delta_1'],2)
        self.assertEqual(counts['right_boundary_no_next'],1);self.assertIsNone(pairs[-1]['exact_equal'])
        self.assertEqual(pairs[0]['next']['row_order'],2)

    def test_duplicate_match_does_not_force_unique_next_witness(self):
        frames=[obs(order=1),obs(order=2,previous=120),obs(order=3,previous=120)]
        counts,pairs=m.pair_constraints(frames)
        self.assertGreater(counts['ambiguous_equal_FramePrevious'],0);self.assertEqual(pairs[0]['all_equal_indices'],[1,2])

    def test_cross_pid_path_scope_or_mapping_are_rejected(self):
        for different in (obs(pid=71),obs(path='/Other'),obs(scope='Other'),obs(tb=m.Timebase(7,3))):
            with self.assertRaises(m.ModelError):m.pair_constraints([obs(),different])
            with self.assertRaises(m.ModelError):m.clock_witness([obs()],[different],m.Timebase(7,3))

    def test_out_of_order_is_visible_not_sorted_away(self):
        frames=[obs(order=2,tick=100),obs(order=1,tick=99)]
        counts,_=m.pair_constraints(frames)
        self.assertEqual(counts['nonincreasing_source_row_order'],1);self.assertEqual(counts['decreased_native_log_integer'],1)
        self.assertEqual(m.clock_witness(frames,[],m.Timebase(1,1))['status'],'nonincreasing_original_order_no_clock_comparison')

    def test_equivalent_layouts_cannot_choose_a_winner(self):
        frames=[obs(order=1),obs(order=2,base=130,previous=120)]
        result=m.model_table(frames,m.Timebase(125,3))
        self.assertEqual(len(result['models']),16);self.assertIsNone(result['selected_model'])
        self.assertTrue(any(len(group)==4 for group in result['identical_start_end_predictions']))
        winners=[v for v in result['models'] if v.get('counts',{}).get('exact_next_previous')==1]
        self.assertEqual(len(winners),6)

    def test_nonzero_hi_produces_distinct_candidate_endpoints(self):
        raw=(5<<32)|10;tb=m.Timebase(1,1)
        self.assertEqual(m.interval(raw,'hi_start_lo_end',False,'device_ticks',tb),(5,10))
        self.assertEqual(m.interval(raw,'hi_start_lo_duration',False,'device_ticks',tb),(5,15))
        # Different predictions alone are not a definition of which one is true.

    def test_float64_is_exact_binary_not_decimal_string(self):
        self.assertEqual(m.float_rational(.1),Fraction(*(.1).as_integer_ratio()))
        self.assertNotEqual(m.float_rational(.1),Fraction(1,10))
        for bad in (True,float('nan'),float('inf')):
            with self.assertRaises(m.ModelError):m.float_rational(bad)

    def test_synthetic_clock_witness_and_negative_controls(self):
        base=m.Timebase(1000000000,4)
        frames=[obs(order=2*i+2,previous=p,tb=base) for i,p in enumerate((100,101,103))]
        samples=[obs('ImageQueueSample',order=2*i+1,sampling=s,tb=base,tick=t) for i,(s,t) in enumerate(((10.,40),(10.25,41),(10.75,43)))]
        result=m.clock_witness(frames,samples,base)
        self.assertEqual(result['main']['rounded_tick_delta_exact_matches_excluding_origin'],2)
        self.assertEqual(result['negative_controls']['assume_nanosecond_native_unit']['rounded_tick_delta_exact_matches_excluding_origin'],0)
        self.assertEqual(result['negative_controls']['reverse_sample_order']['rounded_tick_delta_exact_matches_excluding_origin'],0)
        self.assertFalse(result['clock_equivalence_verified']);self.assertFalse(result['actual_presentation_verified'])

    def test_missing_preceding_sample_is_counted(self):
        frames=[obs(order=1),obs(order=3)];samples=[obs('ImageQueueSample',order=2)]
        result=m.clock_witness(frames,samples,m.Timebase(125,3))
        self.assertEqual(result['unmatched_frames_without_preceding_sample'],1)

    def test_secondary_predicates_have_no_fitted_constants_and_keep_positive(self):
        frames=[obs(order=1),obs(order=2)];frames[1]['fields']['args1']=6<<32
        result=m.secondary_checks(frames)
        self.assertEqual(tuple(result['predeclared_constant_free_equalities']),m.SECONDARY)
        self.assertTrue(result['no_fitted_offset_or_tolerance'])
        self.assertTrue(any(e['hypothesis']=='FrameReady_equals_args1_hi' and e['exact_equal'] for e in result['examples']))

    def test_no_frames_is_not_equivalence_proof(self):
        self.assertEqual(m.model_table([],m.Timebase(1,1))['models'],[])

    def test_decoder_sha_checked_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'bad.py';path.write_text("raise AssertionError('must not execute')")
            with patch.object(m,'DISPLAY_PATH',path),self.assertRaises(m.ModelError):
                with m.field_decoder():pass

    def test_decoder_cache_is_replaced_and_restored(self):
        name='perfcollectios._time_models_reviewed_display';marker=SimpleNamespace(unsafe=True)
        with patch.dict(sys.modules,{name:marker}):
            with m.field_decoder() as display:self.assertIsNot(display,marker)
            self.assertIs(sys.modules[name],marker)

    def test_raw_fixture_preserves_capture_and_derive_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_raw([{}, {'base':130,'previous':120}]):result=m.analyze(source,root/'output')
            self.assertEqual(result['analysis_status'],'completed');self.assertEqual(result['counts']['FrameUpdate'],2)
            self.assertEqual(result['groups'][0]['integer_constraint']['adjacent_exact_matches'],1)
            self.assertEqual(result['source_status']['original_derivation_status'],'failed')

    def test_absent_mapping_keeps_ns_models_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root,mapping=False)
            with fake_raw([{}]):result=m.analyze(source,root/'output')
            self.assertIsNone(result['groups'][0]['timebase'])
            self.assertEqual(result['groups'][0]['clock_witness']['status'],'unknown_timebase_or_no_pairs')

    def test_wrong_hash_and_extents_fail(self):
        for kind in ('sha','extent'):
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp);source=fixture(root)
                entries=list(map(json.loads,(source/'payloads.jsonl').read_text().splitlines()))
                if kind=='sha':entries[-1]['raw_ref']['sha256']='0'*64
                else:entries[-1]['raw_ref']['length']=8
                raw=b''.join(m.encode(e) for e in entries);(source/'payloads.jsonl').write_bytes(raw)
                manifest=json.loads((source/'manifest.json').read_text());manifest['durability']['confirmed_index_bytes']=len(raw)
                (source/'manifest.json').write_bytes(m.encode(manifest))
                with fake_raw([{}]):result=m.analyze(source,root/'output')
                self.assertEqual(result['analysis_status'],'error');self.assertFalse(result['actual_presentation_verified'])

    def test_source_change_is_not_masked(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_raw([{}]) as display:
                original=display.decode_fields
                def changed(*args,**kwargs):
                    result=original(*args,**kwargs);(source/'payloads.bin').write_bytes(b'changed');return result
                with patch.object(display,'decode_fields',side_effect=changed):result=m.analyze(source,root/'output')
            self.assertFalse(result['source_files_unchanged']);self.assertEqual(result['error']['code'],'integrity_error')

    def test_report_reserve_and_ledger_omissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root)
            with fake_raw([{}, {'base':130,'previous':120}]):
                result=m.analyze(source,root/'output',limits=m.Limits(output_bytes=4096,reserve_bytes=4096))
            self.assertEqual(result['analysis_status'],'partial_output_budget');self.assertGreater(result['ledger']['omitted_records'],0)
            self.assertLessEqual(sum(p.stat().st_size for p in (root/'output').iterdir()),4096)

    def test_scan_and_group_budgets_are_explicit(self):
        for limits,expect in ((m.Limits(scan_rows=1),'partial_scan_budget'),(m.Limits(groups=1),'partial_output_budget')):
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp);source=fixture(root)
                with fake_raw([{}, {'pid':71}]):result=m.analyze(source,root/'output',limits=limits)
                self.assertEqual(result['analysis_status'],expect)

    def test_existing_output_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=fixture(root);out=root/'out';out.mkdir();(out/'marker').write_bytes(b'keep')
            with self.assertRaises(ValueError):m.analyze(source,out)
            self.assertEqual((out/'marker').read_bytes(),b'keep')

    def test_actual_raw_594_of_595_and_witness_failures_without_connect(self):
        from pymobiledevice3.services.dvt.instruments.tap import Tap
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
        original=ActivityTraceTap.__init__;providers=[]
        def construct(tap,provider,*args,**kwargs):providers.append(provider);return original(tap,provider,*args,**kwargs)
        with tempfile.TemporaryDirectory() as temp,patch.object(ActivityTraceTap,'__init__',construct), \
             patch.object(Tap,'_service_ref',side_effect=AssertionError('No device service')) as connect:
            out=Path(temp)/'output';result=m.analyze(SOURCE,out);connect.assert_not_called()
            self.assertTrue(providers);self.assertTrue(all(p is None for p in providers))
            self.assertEqual(result['analysis_status'],'completed');self.assertEqual(result['counts']['decoded_rows'],23879)
            self.assertEqual(result['counts']['FrameUpdate'],595);self.assertEqual(result['counts']['ImageQueueSample'],595)
            group=result['groups'][0];constraint=group['integer_constraint']
            self.assertEqual(constraint['adjacent_exact_matches'],594);self.assertEqual(constraint['unique_index_delta_1'],594)
            self.assertEqual(constraint['right_boundary_no_next'],1)
            witness=group['clock_witness'];self.assertEqual(witness['main']['non_origin_comparisons'],594)
            self.assertEqual(witness['main']['rounded_tick_delta_exact_matches_excluding_origin'],0)
            self.assertAlmostEqual(witness['main']['unrounded_delta_residual_ticks']['min']['decimal_approximation'],-378.0001142472,places=6)
            self.assertEqual(group['secondary_predicates']['predeclared_constant_free_equalities']['next_previous_delta_equals_args2_lo']['exact_matches'],126)
            self.assertIsNone(group['time_models']['selected_model']);self.assertFalse(result['actual_presentation_verified'])
            self.assertEqual(result['source_status']['original_derivation_status'],'failed')
            self.assertLessEqual(sum(p.stat().st_size for p in out.iterdir()),8*1024**2)
            with (SOURCE/'payloads.bin').open('rb') as binary:
                for line in (out/'evidence.jsonl').read_text().splitlines():
                    item=json.loads(line)
                    endpoints=[item] if 'payload_ref' in item else [item['current']]+([item['next']] if item['next'] else [])
                    for point in endpoints:
                        ref=point['payload_ref'];binary.seek(ref['offset']);blob=binary.read(ref['length'])
                        self.assertEqual(hashlib.sha256(blob).hexdigest(),ref['sha256'])


if __name__=='__main__':unittest.main()
