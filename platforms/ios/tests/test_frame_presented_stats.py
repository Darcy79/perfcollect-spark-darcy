from private_replay_refs import private_reference
from copy import deepcopy
from fractions import Fraction
import hashlib,json,struct,subprocess,sys,tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from perfcollectios import frame_presented_stats as m

SOURCE=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')

def format_fixture():
 s='Signpost ID is Shared Image Queue ID\nFrames (count, frames) =%{public, signpost.aggregation:count, group=Frames, unit=frames}u\n'
 for field in ('TotalEndToEndWalltime','CPUEndToEndWalltime','GPUEndToEndWalltime','TotalOnGPUWalltime','GPUDoneToCompletedWalltime'):
  for measure in ('average','min','max','stddev'):
   s+=f'Frames_{field} ({field} {measure}, ms) =%{{public, signpost.aggregation:measure_{measure}, group=Frames, type={field}, measure_unit=ms}}.3f\n'
 s+='FrameCommandBuffers (count, command_buffers) =%{public, signpost.aggregation:count, group=FrameCommandBuffers, unit=command_buffers}u\n'
 s+='PresentedFrameIntervals (count, frame-on-glass_intervals) =%{public, signpost.aggregation:count, group=PresentedFrameIntervals, unit=frame-on-glass_intervals}u\n'
 for measure in ('average','min','max','stddev'):
  s+=f'PresentedFrameIntervals_TimeOnGlass (TimeOnGlass {measure}, ms) =%{{public, signpost.aggregation:measure_{measure}, group=PresentedFrameIntervals, type=TimeOnGlass, measure_unit=ms}}.3f\n'
 return s+'%{public, signpost.description:begin_time}llu %{public, signpost.description:end_time}llu'

FORMAT=format_fixture()

def arguments(n=2,glass=16.,command=None,intervals=None,tails=False):
 values=[float(i+1) for i in range(27)];values[0]=n;values[21]=n if command is None else command;values[22]=n if intervals is None else intervals;values[23]=glass
 if tails:values += [0,10]
 args=[];items=[]
 for i,v in enumerate(values):
  integer=i in (0,21,22) or i>=27;kind='uint64' if integer else 'fixed-decimal'
  args.append({'type':kind,'value':v});items.append([kind.encode()+b'\0',int(v).to_bytes(8,'little') if integer else struct.pack('<d',v)])
 return args,items

def record(event,tick,*,pid=100,path='/Game',queue=b'full-nine',scope=b'Process\0',n=2,glass=16.,mapping=True,order=1,**kw):
 args,items=arguments(n,glass,**kw);decoded=m.decode_core(FORMAT,args,items)
 return {'pid':pid,'path':path,'scope':m.raw(scope),'identifier':m.raw(queue),'format_sha256':m.FORMAT_SHA,
  'event_type':event,'native_tick':tick,'native_row':order,'ref':{'seq':1,'offset':0,'length':3,'sha256':hashlib.sha256(b'raw').hexdigest()},
  'time_mapping':{'numerator':7,'denominator':3,'mach_continuous':0,'index_seq':2} if mapping else None,
  'decoded':decoded,'core_fingerprint':m.sha(m.encode(decoded['fields'])),
  'native_process_hash':str(pid),'native_thread_hash':'thread','time_hex':tick.to_bytes(8,'little').hex(),
  'identifier_hex':queue.hex(),'signpost_name':'PresentedFrameStats','raw_scalar_items':items}

def fixture(root):
 source=root/'source';source.mkdir();blob=b'raw'
 ref={'file':'payloads.bin','seq':1,'offset':0,'length':3,'sha256':hashlib.sha256(blob).hexdigest(),'identity':'original_DTX_DATA_payload'}
 index=m.encode({'seq':1,'kind':'data','raw_ref':ref})
 for name,data in [('payloads.bin',blob),('payloads.jsonl',index),('events.jsonl',b'')]: (source/name).write_bytes(data)
 manifest={'status':'failed','capture_status':'completed','derivation_status':'failed','raw_bytes':3,'counts':{'rows':0,'emitted_rows':0},
  'durability':{'schema':'activity-durability-v2','confirmed_source_messages':1,'confirmed_index_bytes':len(index),'confirmed_DATA_bytes':3,'confirmed_event_bytes':0}}
 (source/'manifest.json').write_bytes(m.encode(manifest));return source

class StatsTests(unittest.TestCase):
 def test_format_registration_and_core_count(self):
  self.assertEqual(m.sha(FORMAT.encode()),m.FORMAT_SHA)
  args,items=arguments();result=m.decode_core(FORMAT,args,items)
  self.assertEqual(result['status'],'exact_core_fields');self.assertEqual(len(result['fields']),27)
  self.assertEqual(result['format_conversion_count'],29);self.assertEqual(result['tail_presence'],'absent_not_zero')

 def test_default_describe_is_stdlib_only(self):
  code="import sys;from perfcollectios.frame_presented_stats import describe;assert not any(n.startswith('pymobiledevice3') for n in sys.modules);assert describe()['app_fps']=='not_proven'"
  result=subprocess.run([sys.executable,'-B','-c',code],capture_output=True,text=True,timeout=10)
  self.assertEqual(result.returncode,0,result.stderr)
  result=subprocess.run([sys.executable,'-B','tools/analyze_frame_presented_stats.py'],capture_output=True,text=True,timeout=10)
  self.assertEqual(json.loads(result.stdout)['mode'],'describe')

 def test_missing_arguments_no_shift_and_explicit_zero_tail_distinguished(self):
  args,items=arguments()
  self.assertEqual(m.decode_core(FORMAT,args[:-1],items[:-1])['status'],'argument_count_mismatch')
  args,items=arguments(tails=True)
  result=m.decode_core(FORMAT,args,items)
  self.assertEqual(result['tail_presence'],'provided_both');self.assertEqual(result['explicit_tail_arguments'][0]['value'],0)
  self.assertEqual(m.decode_core(FORMAT,args[:-1],items[:-1])['status'],'argument_count_mismatch')

 def test_joint_format_type_bool_width_and_float_bit_checks(self):
  args,items=arguments()
  self.assertEqual(m.decode_core(FORMAT+' ',args,items)['status'],'unknown_format')
  for bad in (True,2.,-1,2**32):
   changed=deepcopy(args);changed[0]['value']=bad
   self.assertNotEqual(m.decode_core(FORMAT,changed,items)['status'],'exact_core_fields')
  changed=deepcopy(args);changed[1]['value']=float('nan')
  self.assertNotEqual(m.decode_core(FORMAT,changed,items)['status'],'exact_core_fields')
  args,items=arguments();args[1]['value']=-0.;items[1][1]=struct.pack('<d',0.)
  self.assertEqual(m.decode_core(FORMAT,args,items)['status'],'argument_bits_mismatch')

 def test_raw_scalar_padding_width_and_nonfinite_not_silently_coerced(self):
  self.assertEqual(m.scalar_item([b'uint64',b'\x01\0'])['value'],1)
  for item in ([b'uint64',b'x'*10],[b'uint64',b'x'*9],[b'fixed-decimal',struct.pack('<d',float('inf'))],[b'uint64',None]):
   with self.assertRaises(m.StatsError):m.scalar_item(item)

 def test_native_argument_rows_match_full_key_and_bits(self):
  row=record('Begin',10);args=[]
  for i,item in enumerate(row['raw_scalar_items']):args.append({**{k:row[k] for k in ('native_process_hash','native_thread_hash','time_hex','identifier_hex','format_sha256','signpost_name')},
   'argument_index':i,'raw_value':m.raw([item]),'ref':row['ref'],'native_row':i+2})
  result=m.attach_arguments([row],args)
  self.assertEqual(result['exact_matches'],27);self.assertEqual(row['argument_table_indices'],list(range(27)))
  self.assertFalse(row['argument_table_tail_present'])

 def test_duplicate_missing_or_cross_process_argument_join_is_insufficient(self):
  for mode in ('duplicate','other_pid','ambiguous_main'):
   row=record('Begin',10);item=row['raw_scalar_items'][0]
   support={**{k:row[k] for k in ('native_process_hash','native_thread_hash','time_hex','identifier_hex','format_sha256','signpost_name')},
    'argument_index':0,'raw_value':m.raw([item]),'ref':row['ref'],'native_row':2}
   supports=[support,support] if mode=='duplicate' else [support]
   if mode=='other_pid':support['native_process_hash']='other'
   rows=[row,deepcopy(row)] if mode=='ambiguous_main' else [row]
   result=m.attach_arguments(rows,supports)
   self.assertGreater(result['missing_duplicate_or_mismatch'],0);self.assertEqual(result['exact_matches'],0)

 def test_native_begin_end_pairs_are_not_twice_independent_counts(self):
  result=m.analyze_windows([record('Begin',10),record('End',20)],m.Limits())
  self.assertEqual(len(result['windows']),1);self.assertTrue(result['windows'][0]['core_values_bitwise_equal'])
  self.assertEqual(result['groups'][0]['raw_sum_paired_end_counts_not_unique_frame_count']['Frames'],2)
  self.assertEqual(result['groups'][0]['hypotheses']['every_Begin_End_row_is_independent_count_contribution'],'refuted')

 def test_distinct_counters_not_aliased(self):
  rows=[record('Begin',10,n=3,command=4,intervals=2),record('End',20,n=3,command=4,intervals=2)]
  counts=m.analyze_windows(rows,m.Limits())['windows'][0]['end_counts']
  self.assertEqual(counts,{'Frames':3,'FrameCommandBuffers':4,'PresentedFrameIntervals':2})

 def test_disjoint_overlap_duplicate_and_cumulative_models(self):
  rows=[record('Begin',10,n=4),record('End',20,n=4),record('Begin',21,n=2),record('End',30,n=2)]
  result=m.analyze_windows(rows,m.Limits());group=result['groups'][0]
  self.assertEqual(group['counts']['adjacent_plus_one_native_tick'],1)
  self.assertEqual(group['hypotheses']['monotonic_cumulative_counts_without_reset'],'refuted')
  self.assertEqual(group['hypotheses']['flat_disjoint_encoded_windows'],'compatible_not_certified')
  overlap=[record('Begin',10),record('End',20),record('Begin',15),record('End',25)]
  self.assertEqual(m.analyze_windows(overlap,m.Limits())['groups'][0]['counts']['overlapping_encoded_windows'],1)
  duplicate=[record('Begin',10),record('End',20)]*2
  self.assertEqual(m.analyze_windows(duplicate,m.Limits())['groups'][0]['counts']['duplicate_native_windows'],1)

 def test_pid_path_scope_queue_never_cross_pair(self):
  variants=[{'pid':200},{'path':'other'},{'scope':b'Other'},{'queue':b'another-nine'}]
  for variant in variants:
   result=m.analyze_windows([record('Begin',10),record('End',20,**variant)],m.Limits())
   self.assertEqual(result['windows'],[])

 def test_nested_and_window_boundaries_not_filled(self):
  rows=[record('End',5),record('Begin',10),record('Begin',11),record('End',20),record('Begin',30)]
  result=m.analyze_windows(rows,m.Limits());self.assertFalse(result['windows'])
  counts=result['groups'][0]['counts']
  self.assertEqual(counts['left_boundary_or_orphan_end'],1);self.assertEqual(counts['right_boundary_unclosed_begin'],1)
  self.assertEqual(counts['ambiguous_pair_not_selected'],1)

 def test_unknown_changed_mapping_no_seconds_and_known_other_ratio_exact(self):
  no=m.analyze_windows([record('Begin',10,mapping=False),record('End',20,mapping=False)],m.Limits())['windows'][0]
  self.assertIsNone(no['conditional_duration_seconds'])
  rows=[record('Begin',10),record('End',20)]
  known=m.analyze_windows(rows,m.Limits())['windows'][0]['conditional_duration_seconds']
  self.assertEqual(Fraction(known['numerator'],known['denominator']),Fraction(70,3*10**9))
  rows[1]['time_mapping']['index_seq']=3
  self.assertIsNone(m.analyze_windows(rows,m.Limits())['windows'][0]['conditional_duration_seconds'])

 def test_zero_count_and_zero_mean_not_infinite_fps(self):
  result=m.analyze_windows([record('Begin',10,n=0,glass=0.),record('End',20,n=0,glass=0.)],m.Limits())
  self.assertIsNone(result['windows'][0]['inverse_TimeOnGlass_average_candidate'])
  self.assertEqual(result['groups'][0]['counts']['zero_Frames'],1)
  self.assertFalse(result['windows'][0]['actual_presentation_verified'])
  large=m.ratio(Fraction(10)**400);self.assertIsNone(large['approximation']);self.assertGreater(large['numerator'],0)

 def test_reader_sha_and_cache_restore(self):
  with patch.object(m,'READER_SHA','0'*64),self.assertRaises(m.StatsError):
   with m.reader_module():pass
  key='perfcollectios._presented_stats_reader';sentinel=object()
  with patch.dict(sys.modules,{key:sentinel}):
   with m.reader_module() as reader:self.assertIsNot(reader,sentinel)
   self.assertIs(sys.modules[key],sentinel)

 def test_exclusive_output_invalid_pid_and_source_change(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root);out=root/'out';out.mkdir()
   with self.assertRaises(ValueError):m.analyze(source,1,out)
   with self.assertRaises(ValueError):m.analyze(source,True,root/'new')
   def mutated(*a):
    (source/'payloads.bin').write_bytes(b'changed')
    return [],[],[],{'counts':{},'omitted':{},'capture_status':'completed','original_derivation_status':'failed','argument_checks':{'missing_duplicate_or_mismatch':0}}
   with patch.object(m,'capture_raw',mutated):result=m.analyze(source,100,root/'changed')
   self.assertEqual(result['error']['code'],'source_changed')

 def test_summary_and_queue_quotas(self):
  rows=[record('Begin',10),record('End',20),record('Begin',30,queue=b'other'),record('End',40,queue=b'other')]
  self.assertEqual(m.analyze_windows(rows,m.Limits(queues=1))['omitted_queue_records'],2)
  status={'counts':{},'omitted':{},'capture_status':'completed','original_derivation_status':'failed','argument_checks':{'missing_duplicate_or_mismatch':0}}
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root)
   for row in rows:row.pop('raw_scalar_items',None)
   with patch.object(m,'capture_raw',return_value=(rows,[],[],status)):
    result=m.analyze(source,100,root/'out',limits=m.Limits(output_bytes=4096,reserve_bytes=4096))
   self.assertTrue(result['details_omitted']);self.assertEqual(result['analysis_status'],'coverage_insufficient')
   self.assertEqual(result['original_derivation_status'],'failed')
   self.assertLessEqual(sum(p.stat().st_size for p in (root/'out').iterdir()),4096)

 def test_bad_raw_ref_and_scan_quota_do_not_claim_full_coverage(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);source=fixture(root);entry=json.loads((source/'payloads.jsonl').read_bytes());entry['raw_ref']['sha256']='0'*64
   (source/'payloads.jsonl').write_bytes(m.encode(entry))
   result=m.analyze(source,100,root/'bad');self.assertEqual(result['analysis_status'],'error')
   result=m.analyze(SOURCE,3040,root/'limited',limits=m.Limits(scan_rows=1))
   self.assertEqual(result['analysis_status'],'coverage_insufficient')
   self.assertTrue(result['source_status']['parse_stopped_mid_payload'])

 def test_scan_limits_keep_default_and_reject_unbounded_values(self):
  self.assertEqual(m.Limits().scan_rows,32768)
  self.assertEqual(m.Limits(scan_rows=65536).scan_rows,65536)
  for value in (0,65537,True,65536.):
   with self.assertRaises(ValueError):m.Limits(scan_rows=value)
  self.assertEqual(vars(m.Limits(scan_rows=65536)) | {'scan_rows':32768},vars(m.Limits()))

 def test_scan_boundary_counts_both_tables_and_stops_before_extra_row(self):
  # Exercise the actual observer/stop path without SDK parsing or target rows.
  with tempfile.TemporaryDirectory() as temp:
   source=fixture(Path(temp));ref=json.loads((source/'payloads.jsonl').read_bytes())['raw_ref']
   for cap,total,stopped in ((32768,32767,False),(32768,32768,False),(32768,32769,True),
                              (65536,32769,False),(65536,65536,False),(65536,65537,True)):
    processed=[]
    tap=SimpleNamespace(tables=[SimpleNamespace(name=name,columns=['process']) for name in ('os-signpost','os-signpost-arg')],
                        stack=[None],_carry=b'',_handle_end_row=lambda word:processed.append(word))
    def feed(blob):
     for index in range(total):tap._handle_end_row(index%2)
     return iter(())
    reader=SimpleNamespace(EvidenceError=RuntimeError,_load_json=lambda *args:{'capture_status':'completed','derivation_status':'failed'},
     _prepare_source=lambda *args:{'index':[{'kind':'data','raw_ref':ref}],'durability':{}},
     Limits=lambda:None,_SDKReplayParser=lambda limits:SimpleNamespace(tap=tap,feed=feed))
    *unused,status=m.capture_raw(source,100,reader,m.Limits(scan_rows=cap))
    accepted=min(total,cap)
    self.assertEqual(status['counts']['scanned_signpost_rows'],accepted)
    self.assertEqual(status['counts']['os-signpost']+status['counts']['os-signpost-arg'],accepted)
    self.assertEqual(len(processed),accepted)
    self.assertEqual(status['parse_stopped_mid_payload'],stopped)
    self.assertEqual(status['omitted'],{'scan_budget':1} if stopped else {})
    self.assertNotIn('_handle_end_row',tap.__dict__)

 def test_real_high_rate_completes_and_default_baselines_are_identical(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  public=Path(__file__).resolve().parents[3].joinpath('docs-local')
  cases=[(private_reference('capture_case_3'),private_reference('capture_case_4'),32768),
         (private_reference('capture_case_5'),private_reference('capture_case_6'),32768),
         (private_reference('capture_case_7'),private_reference('capture_case_8'),32768),
         (private_reference('capture_case_7'),None,65536)]
  with tempfile.TemporaryDirectory() as temp,patch.object(Tap,'_service_ref',side_effect=AssertionError('No device')) as connect:
   for index,(case,baseline,cap) in enumerate(cases):
    output=Path(temp)/str(index)
    report=m.analyze(public/case/'evidence',4085,output,limits=m.Limits(scan_rows=cap))
    self.assertTrue(report['source_files_unchanged'])
    self.assertEqual(report['original_derivation_status'],'failed')
    if baseline:
     for name in ('stats.json','report.json'):
      self.assertEqual((output/name).read_bytes(),(public/baseline/name).read_bytes())
    else:
     self.assertEqual(report['analysis_status'],'completed')
     self.assertEqual(report['counts'],{'records':20,'argument_rows':540,'metadata':4,'windows':10})
     self.assertGreater(report['source_status']['counts']['scanned_signpost_rows'],32768)
     self.assertLessEqual(report['source_status']['counts']['scanned_signpost_rows'],65536)
     self.assertFalse(report['source_status']['omitted'])
     self.assertFalse(report['source_status']['parse_stopped_mid_payload'])
   connect.assert_not_called()

 def test_explicit_offline_parser_limits_and_native_byte_boundaries(self):
  for key,value in (('parser_string_bytes',32769),('parser_string_bytes',True),('parser_string_bytes',32768.),
                    ('parser_stack',8193),('parser_tables',257),('message_bytes',1024**2+1)):
   with self.assertRaises(ValueError):m.OfflineParserLimits(**{key:value})
  with m.reader_module() as reader:
   self.assertEqual(reader.Limits().parser_string_bytes,8192)
   for profile,cap in (('default',8192),('value-32k',32768)):
    limits=m.parser_limits(reader,profile);parser=reader._SDKReplayParser(limits)
    self.assertEqual(limits.parser_stack,8192);self.assertEqual(limits.parser_tables,256)
    self.assertEqual(limits.message_bytes,1024**2)
    for n in (cap-1,cap,cap+1):
     for wrapped in (False,True):
      parser.tap.stack.clear();value=b'x'*n;value=(value,) if wrapped else value
      if n<=cap:parser.tap.stack.append(value);self.assertEqual(len(parser.tap.stack),1)
      else:
       with self.assertRaises(reader.EvidenceError) as caught:parser.tap.stack.append(value)
       self.assertEqual(caught.exception.evidence,{'value_bytes':n,'limit':cap})
       self.assertFalse(parser.tap.stack)
    parser.tap._handle_table_reset(0)
    with self.assertRaises(reader.EvidenceError):parser.tap.stack.append(b'x'*(cap+1))
   with self.assertRaises(ValueError):m.parser_limits(reader,'unbounded')

 def test_reader_error_diagnostics_are_bounded_without_raw_values(self):
  with m.reader_module() as reader:
   error=reader.EvidenceError('budget_exceeded','r'*1000,stage='parse',
    evidence={'value_bytes':32769,'limit':32768,'raw_value':b'x'*32769})
   result=m.error_summary(error,reader)
   self.assertEqual(result['code'],'budget_exceeded');self.assertEqual(result['stage'],'parse')
   self.assertEqual(result['reason'],'r'*256)
   self.assertEqual(result['evidence'],{'value_bytes':32769,'limit':32768})
   self.assertEqual(result['evidence_fields_omitted'],1)
   self.assertLess(len(m.encode(result)),1024)

 def test_real_home_default_failure_is_diagnostic_and_explicit_profile_completes(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  source=Path(__file__).resolve().parents[3].joinpath(private_reference('capture_case_9'))
  with tempfile.TemporaryDirectory() as temp,patch.object(Tap,'_service_ref',side_effect=AssertionError('No device')) as connect:
   root=Path(temp)
   failed=m.analyze(source,4159,root/'default',limits=m.Limits(scan_rows=65536))
   self.assertEqual(failed['analysis_status'],'error');self.assertTrue(failed['source_files_unchanged'])
   self.assertEqual(failed['error']['code'],'budget_exceeded');self.assertEqual(failed['error']['stage'],'parse')
   self.assertEqual(failed['error']['evidence'],{'value_bytes':32712,'limit':8192})
   self.assertEqual(failed['error']['offline_context']['ref']['seq'],188)
   self.assertEqual(set(failed['error']['offline_context']['ref']),{'seq','offset','length','sha256'})
   self.assertNotIn('counts',failed) # Failed analysis is not a zero-frame observation.
   completed=m.analyze(source,4159,root/'extended',limits=m.Limits(scan_rows=65536),parser_profile='value-32k')
   self.assertEqual(completed['analysis_status'],'completed');self.assertTrue(completed['source_files_unchanged'])
   self.assertEqual(completed['original_derivation_status'],'failed')
   self.assertEqual(completed['counts'],{'records':14,'argument_rows':378,'metadata':4,'windows':7})
   self.assertEqual(completed['offline_parser_profile']['limits']['parser_string_bytes'],32768)
   self.assertFalse(completed['source_status']['omitted']);self.assertEqual(completed['source_status']['carry_bytes'],0)
   connect.assert_not_called()

 def test_extended_parser_preserves_historical_A_30_60_90_outputs(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  public=Path(__file__).resolve().parents[3].joinpath('docs-local');local=Path('docs-local/ios-frame-presented-stats-20261102')
  cases=[(SOURCE,3040,local/'real-final',32768),
   (public/private_reference('capture_case_10'),4085,public/private_reference('capture_case_6'),32768),
   (public/private_reference('capture_case_11'),4085,public/private_reference('capture_case_4'),32768),
   (public/private_reference('capture_case_12'),4085,local/'high-rate-fix-20261103/real-90',65536)]
  with tempfile.TemporaryDirectory() as temp,patch.object(Tap,'_service_ref',side_effect=AssertionError('No device')) as connect:
   for i,(source,pid,baseline,cap) in enumerate(cases):
    output=Path(temp)/str(i);report=m.analyze(source,pid,output,limits=m.Limits(scan_rows=cap),parser_profile='value-32k')
    self.assertEqual((output/'stats.json').read_bytes(),(baseline/'stats.json').read_bytes())
    expected=json.loads((baseline/'report.json').read_bytes());expected['offline_parser_profile']={'name':'value-32k','limits':vars(m.OfflineParserLimits())}
    self.assertEqual(report,expected)
   connect.assert_not_called()


 def test_real_twenty_rows_native_args_and_ten_windows_without_connect(self):
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
  handler=ActivityTraceTap._handle_end_row
  with tempfile.TemporaryDirectory() as temp,patch.object(Tap,'_service_ref',side_effect=AssertionError('No device')) as connect:
   output=Path(temp)/'out';report=m.analyze(SOURCE,3040,output);connect.assert_not_called()
   self.assertIs(ActivityTraceTap._handle_end_row,handler)
   self.assertEqual(report['analysis_status'],'completed');self.assertTrue(report['source_files_unchanged'])
   self.assertEqual(report['counts'],{'records':20,'argument_rows':540,'metadata':4,'windows':10})
   status=report['source_status'];self.assertEqual(status['counts']['scanned_signpost_rows'],31048)
   self.assertEqual(status['counts']['SDK_yielded_message_rows'],23879)
   self.assertEqual(status['argument_checks']['exact_matches'],540)
   self.assertEqual(status['argument_checks']['tail_argument_rows_observed'],0)
   data=json.loads((output/'stats.json').read_bytes());group=data['window_analysis']['groups'][0]
   self.assertEqual(group['counts']['duplicate_core_begin_end'],10)
   self.assertEqual(group['counts']['adjacent_plus_one_native_tick'],9)
   self.assertEqual(group['raw_sum_paired_end_counts_not_unique_frame_count']['Frames'],609)
   self.assertEqual(group['hypotheses']['monotonic_cumulative_counts_without_reset'],'refuted')
   self.assertTrue(all(r['identifier']['length']==9 and r['decoded']['tail_presence']=='absent_not_zero' for r in data['records']))
   self.assertEqual(data['metadata_association'][0]['metadata_record_indices'],[0,1,2,3])
   checked=set()
   def visit(v):
    if isinstance(v,list):
     for x in v:visit(x)
    elif isinstance(v,dict):
     for key in ('ref','begin_ref','end_ref','argument_row_ref'):
      if isinstance(v.get(key),dict):
       ref=v[key];identity=(ref['offset'],ref['length'],ref['sha256'])
       if identity not in checked:
        with (SOURCE/'payloads.bin').open('rb') as stream:stream.seek(ref['offset']);blob=stream.read(ref['length'])
        self.assertEqual(hashlib.sha256(blob).hexdigest(),ref['sha256']);checked.add(identity)
     for x in v.values():visit(x)
   visit(data);self.assertTrue(checked)
   self.assertLessEqual(sum(p.stat().st_size for p in output.iterdir()),8*1024**2)

if __name__=='__main__':unittest.main()
