"""Same run_capture confirmed-ledger native path, fed recorded DATA, no device."""
import asyncio,copy,hashlib,json,struct,tempfile,time,unittest
import types,sys
from pathlib import Path
from unittest.mock import patch
from perfcollectios import activity_frame_probe as probe,native_activity_decoder as native
from perfcollectios import frame_presented_stats as stats
from test_native_activity_decoder import CASES,PUBLIC,op,push

def notice(mapping):
 if mapping is None:return {'notice':'replay-notice-without-mapping'}
 return {'notice':'Time Mapping','info':{k:mapping[v] for k,v in (
  ('DTActivityTraceTapDeviceMachContinuousTimeKey','mach_continuous'),
  ('DTActivityTraceTapDeviceTimeIntervalSince1970Key','since1970'),
  ('DTActivityTraceTapDeviceMachTimebaseNumeratorKey','numerator'),('DTActivityTraceTapDeviceMachTimebaseDenominatorKey','denominator'))}}

class ReplaySession:
 def __init__(self,source=None,*,delay=.002,messages=None):
  self.delay=delay;self.eof_at=None;self.started_at=None;self.closed=False;self.index=0
  self.stream=None
  if source is not None:
   self.source=Path(source)
   with stats.reader_module() as reader:
    self.original=reader._load_json(self.source/'manifest.json',1024**2,'manifest')
    self.prepared=reader._prepare_source(self.source,self.original,reader.Limits())
   self.entries=self.prepared['index']
  else:self.entries=messages
 @property
 def parser(self):raise AssertionError('Legacy parser must not be accessed by native mode')
 async def start(self):
  self.started_at=time.monotonic()
  if hasattr(self,'source'):self.stream=(self.source/'payloads.bin').open('rb')
 async def read(self):
  await asyncio.sleep(self.delay)
  if self.index==len(self.entries):self.eof_at=time.monotonic();raise EOFError('confirmed replay end, not device disconnect')
  e=self.entries[self.index];self.index+=1
  if self.stream is None:return e
  if e['kind']=='plist':return 'plist',notice(e.get('time_mapping'))
  r=e['raw_ref'];self.stream.seek(r['offset']);b=self.stream.read(r['length'])
  assert len(b)==r['length'] and stats.sha(b)==r['sha256'];return 'data',b
 async def stop_receiving(self):pass
 async def close(self):
  self.closed=True
  if self.stream:self.stream.close()

def config(output,pid=3040,**updates):
 value={'execute':True,'allow_all_process':True,'review':'native-confirmed-replay-20261103',
  'app_id':'com.synthetic.replay','pid':pid,'output':str(output),'transport':{'kind':'usb','serial':'no-device-replay'},
  'synthetic':True,'derivation_backend':'native-frames-v1','limits':{'duration_s':10}}
 value.update(updates);return value

def normalized(value):
 if isinstance(value,list):return [normalized(x) for x in value]
 if isinstance(value,dict):
  return {k:normalized(v) for k,v in value.items() if k!='host_received_at'}
 return value

def encode_native(value):
 if value is None:return op(0x68)
 if isinstance(value,list):
  assert 0<len(value)<255
  return b''.join(encode_native(x) for x in value)+op(0x69,len(value))
 assert type(value) is bytes
 words=(len(value)*8-1)//14;assert words*14//8+1==len(value)
 padding=len(value)*8-words*14;number=int.from_bytes(value,'big');assert not number&((1<<padding)-1)
 number>>=padding
 return b''.join(struct.pack('<H',((number>>(14*i))&0x3fff)|(0xc000 if i==0 else 0x8000)) for i in reversed(range(words)))

def output_pressure_stream(records=256,path_bytes=8192,alternate=False,large_process=False):
 source=PUBLIC/CASES[0][1]/'evidence';template=None
 with native.Decoder(3040) as d,(source/'payloads.bin').open('rb') as stream:
  for line in (source/'payloads.jsonl').read_bytes().splitlines():
   e=json.loads(line)
   if e['kind']!='data':continue
   r=e['raw_ref'];stream.seek(r['offset']);blob=stream.read(r['length'])
   if not blob.startswith(b'bplist'):d.feed(blob,e['seq'])
   for row in d.rows:
    data=dict(zip(row['columns'],row['values']))
    if row['table']=='os-signpost' and stats.text(data.get('name'))=='PresentedFrameStats':template=copy.deepcopy(row);break
   if template is not None:break
 assert template is not None
 values=template['values'];columns=template['columns']
 if large_process:values[columns.index('process')].extend([b'x'*8191+b'\0']*2)
 if path_bytes is not None:values[columns.index('process-image-path')]=b'/'+b'x'*(path_bytes-2)+b'\0'
 schema=op(0x68)*2+push(b'os-signpost\0')[0]+b''.join(push(x.encode()+b'\0')[0] for x in columns)+op(0x69,len(columns))+op(1)
 constants=b''.join(encode_native(x) for x in values)
 if alternate:
  constants+=push(b'End\0')[0]
  end_tick=(int.from_bytes(values[columns.index('time')],'little')+24000000).to_bytes(8,'little')
  constants+=encode_native(end_tick);rows=b''
  for i in range(records):
   for j,col in enumerate(columns):
    index=(len(columns) if col=='event-type' else len(columns)+1) if i%2 and col in ('event-type','time') else j
    rows+=op(0x65,len(columns)+2+j-index-1)
   rows+=op(2)
 else:rows=(op(0x65,len(columns)-1)*len(columns)+op(2))*records
 return schema+constants+rows

async def replay(source,output,pid,*,delay=.002,emit_delay=0,emit_fail_after=None,stop_after=None,limits=None):
 session=ReplaySession(source,delay=delay);emitted=[];first=None;stop=asyncio.Event();confirmed=set();committed=set();consumers=[]
 original_index=probe._Output._append_index;original_events=probe._Output.write_events
 original_feed=native.NativeDerivation.feed_confirmed;original_init=native.NativeDerivation.__init__
 def idx(self,record):original_index(self,record);confirmed.add(record['seq'])
 def identity(e):return (e['role'],e['native']['native_row'],e['native']['ref']['seq'])
 def events(self,rows):original_events(self,rows);committed.update(identity(e) for e in rows)
 def feed(self,current,payload):
  assert current['seq'] in confirmed,'feed before DATA+INDEX fsync'
  return original_feed(self,current,payload)
 def init(self,*args,**kw):original_init(self,*args,**kw);consumers.append(self)
 def emit(e):
  nonlocal first
  assert identity(e) in committed,'ACK before event fsync'
  if first is None:first=time.monotonic()
  if e['role']=='record' and not hasattr(session,'first_record_at'):session.first_record_at=time.monotonic()
  if emit_fail_after is not None and len(emitted)>=emit_fail_after:raise RuntimeError('injected ACK consumer failure')
  emitted.append(copy.deepcopy(e))
  if emit_delay:time.sleep(emit_delay)
  if stop_after is not None and len(emitted)>=stop_after:stop.set()
 c=config(output,pid)
 if limits is not None:c['limits']=limits
 from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap
 from pymobiledevice3.services.dvt.instruments.tap import Tap
 with patch.object(probe._Output,'_append_index',idx),patch.object(probe._Output,'write_events',events),\
      patch.object(native.NativeDerivation,'feed_confirmed',feed),patch.object(native.NativeDerivation,'__init__',init),\
      patch.object(probe,'_open_real_provider',side_effect=AssertionError('No device')) as opened,\
      patch.object(ActivityTraceTap,'_parse',side_effect=AssertionError('No Python VM')),\
      patch.object(native,'capture_frame_stats',side_effect=AssertionError('No offline capture substitute')),\
      patch.object(Tap,'_service_ref',side_effect=AssertionError('No service')):
  result=await probe.run_capture(c,emit=emit,stop_event=stop,session_factory=lambda *args:session)
  opened.assert_not_called()
 return result,session,emitted,first,consumers[0]

class NativeRealtimeTests(unittest.TestCase):
 def test_native_sdk_session_disables_old_parser_and_default_matches_frozen(self):
  from test_activity_frame_probe import FakeSession,FakeParser
  from pymobiledevice3.services.dvt.instruments.tap import Tap
  with patch.object(probe,'_Parser',side_effect=AssertionError('No legacy VM construction')),\
       patch.object(Tap,'_service_ref',side_effect=AssertionError('No service')):
   session=probe._make_sdk_session(None,probe.Limits(),python_parser=False)
   self.assertIsNone(session.parser);asyncio.run(session.close())
  path=Path('docs-local/ios-native-realtime-20261103/baseline/activity_frame_probe.py')
  name='perfcollectios._frozen_probe_before_native';module=types.ModuleType(name);module.__file__=str(path);sys.modules[name]=module
  try:
   exec(compile(path.read_bytes(),str(path),'exec'),module.__dict__)
   self.assertEqual(probe.describe(),module.describe())
   with tempfile.TemporaryDirectory() as temp,patch.object(native,'NativeDerivation',side_effect=AssertionError('Default must not select native')):
    results=[]
    for i,implementation in enumerate((module,probe)):
     c=config(Path(temp)/str(i));c.pop('derivation_backend')
     session=FakeSession(None,probe.Limits(),messages=[('data',b'fixture'),EOFError('end')],parser=FakeParser({b'fixture':[{}]}))
     emitted=[];r=asyncio.run(implementation.run_capture(c,emit=emitted.append,session_factory=lambda *args:session))
     results.append((r,normalized(emitted)))
    for key in ('status','limits','counts','raw_bytes','capture_status','derivation_status'):
     self.assertEqual(results[0][0][key],results[1][0][key])
    self.assertEqual(results[0][1],results[1][1])
  finally:sys.modules.pop(name,None)

 def test_five_real_streams_through_live_probe_confirm_before_feed_and_ACK(self):
  with tempfile.TemporaryDirectory() as temp:
   for name,case,pid,baseline in CASES:
    with self.subTest(case=name):
     source=PUBLIC/case/'evidence';before=stats.hashes(source);out=Path(temp)/name
     result,session,emitted,first,consumer=asyncio.run(replay(source,out,pid,limits={'duration_s':10,'rows':1} if name=='A' else None))
     self.assertEqual(result['derivation_status'],'completed',result.get('pipeline_errors'))
     self.assertEqual(result['native_derivation']['decode_status'],'completed')
     self.assertLess(first,session.eof_at);self.assertTrue(session.closed)
     self.assertLess(session.first_record_at,session.eof_at)
     self.assertEqual(stats.hashes(source),before);self.assertEqual(result['raw_bytes'],session.original['raw_bytes'])
     self.assertEqual(result['native_derivation']['committed_event_rows'],len(emitted))
     expected=json.loads((baseline/'stats.json').read_bytes());view=consumer.snapshot()
     for key in ('records','native_argument_rows','metadata','window_analysis'):
      self.assertEqual(normalized(view[key]),normalized(expected[key]))
     self.assertEqual(result['counts']['rows'],len(expected['records'])+len(expected['native_argument_rows'])+len(expected['metadata']))
     for e in emitted:
      key={'record':'records','argument':'native_argument_rows','metadata':'metadata'}[e['role']]
      match=next(row for row in expected[key] if row['native_row']==e['native']['native_row'])
      for field,value in e['native'].items():self.assertEqual(normalized(value),normalized(match[field]))
     self.assertLessEqual((out/'events.jsonl').stat().st_size+(out/'native-summary.json').stat().st_size+(out/'manifest.json').stat().st_size,8*1024**2)

 def test_slow_consumer_ACK_failure_user_stop_and_deadline(self):
  source=PUBLIC/CASES[0][1]/'evidence'
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp)
   slow,session,events,first,consumer=asyncio.run(replay(source,root/'slow',3040,delay=0,emit_delay=.001))
   self.assertEqual(slow['derivation_status'],'completed');self.assertGreater(slow['pipeline']['event_derivation']['peak_durable_backlog_messages'],0)
   failed,session,events,first,consumer=asyncio.run(replay(source,root/'ack-failure',3040,emit_fail_after=3))
   self.assertEqual(failed['derivation_status'],'failed');self.assertEqual(failed['counts']['emitted_rows'],3)
   self.assertGreaterEqual(failed['counts']['rows'],3);self.assertEqual(failed['raw_bytes'],session.original['raw_bytes'])
   stopped,session,events,first,consumer=asyncio.run(replay(source,root/'stop',3040,stop_after=4))
   self.assertEqual(stopped['capture_stop_reason'],'user_stop');self.assertGreater(len(events),0)
   cut,session,events,first,consumer=asyncio.run(replay(source,root/'deadline',3040,delay=.005,limits={'duration_s':.15}))
   self.assertEqual(cut['capture_stop_reason'],'duration_limit');self.assertLess(cut['raw_bytes'],session.original['raw_bytes'])

 def test_DLL_ABI_capacity_preflight_before_source_open_and_no_fallback(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp)
   async def invalid(c):
    with patch.object(probe,'_open_real_provider',side_effect=AssertionError('Must fail before opening')) as opened:
     with self.assertRaises(probe.ProbeError) as caught:await probe.run_capture(c,emit=lambda e:None)
     self.assertEqual(caught.exception.code,'native_preflight');self.assertFalse(caught.exception.evidence['device_opened'])
     opened.assert_not_called()
   asyncio.run(invalid(config(root/'missing',native_dll=str(root/'missing.dll'))))
   bad=root/'bad.dll';bad.write_bytes(b'not a PE DLL')
   asyncio.run(invalid(config(root/'wrong-sha',native_dll=str(bad))))
   asyncio.run(invalid(config(root/'capacity',native_capacity={**native.asdict(native.Capacity()),'nodes':1})))
   with patch.object(native,'Decoder',side_effect=ValueError('Unsupported native ABI')):
    asyncio.run(invalid(config(root/'abi')))
   self.assertFalse((root/'missing').exists());self.assertFalse((root/'abi').exists())
   c=config(root/'parent',native_dll=str(root/'missing.dll'));c.pop('synthetic')
   parent=probe.run_with_parent_deadline(c)
   self.assertEqual(parent['error']['code'],'native_preflight');self.assertFalse(parent['device_commands']);self.assertFalse(parent['network_calls'])

 def test_parser_failure_keeps_committed_selected_prefix_and_raw_continues(self):
  source=PUBLIC/CASES[0][1]/'evidence'
  original=native.NativeDerivation.feed_confirmed
  def damaged(self,current,payload):
   events=original(self,current,payload)
   if self.decoded_events>100 and self.pending_error is None:
    self.pending_error=native.NativeError({'error_code':4,'error_actual':0x7000,'error_limit':0},'injected opcode corruption after target prefix')
   return events
  with tempfile.TemporaryDirectory() as temp,patch.object(native.NativeDerivation,'feed_confirmed',damaged):
   result,session,events,first,consumer=asyncio.run(replay(source,Path(temp)/'out',3040))
   self.assertEqual(result['derivation_status'],'failed');self.assertGreater(len(events),0)
   self.assertEqual(result['raw_bytes'],session.original['raw_bytes'])
   self.assertGreater(len(consumer.snapshot()['window_analysis']['windows']),0)

 def test_real_probe_8MiB_output_sink_exhaustion_and_disk_failure(self):
  blob=output_pressure_stream()
  self.assertLess(len(blob),1024**2)
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);session=ReplaySession(messages=[('data',blob)],delay=0);events=[]
   result=asyncio.run(probe.run_capture(config(root/'full'),emit=events.append,session_factory=lambda *args:session))
   self.assertEqual(result['derivation_status'],'failed');self.assertEqual(result['status'],'failed')
   self.assertEqual(result['native_derivation']['decode_status'],'completed')
   self.assertGreater(len(events),0)
   self.assertTrue(any(e['code']=='budget_exceeded' and e['stage']=='derive' for e in result['pipeline_errors']))
   self.assertLessEqual(sum((root/'full'/name).stat().st_size for name in ('events.jsonl','native-summary.json','manifest.json')),8*1024**2)
   self.assertGreater((root/'full/events.jsonl').stat().st_size,7*1024**2)
   source=PUBLIC/CASES[0][1]/'evidence';original=probe._Output.write_events;calls=0
   def fail_disk(self,rows):
    nonlocal calls
    calls+=1
    if calls==3:raise OSError('injected event disk failure')
    return original(self,rows)
   with patch.object(probe._Output,'write_events',fail_disk):
    failed,session,events,first,consumer=asyncio.run(replay(source,root/'disk',3040))
   self.assertEqual(failed['derivation_status'],'failed');self.assertGreater(len(events),0)
   self.assertEqual(failed['raw_bytes'],session.original['raw_bytes'])
   self.assertEqual((root/'disk/events.jsonl').stat().st_size,failed['durability']['confirmed_event_bytes'])

 def test_actual_bad_C_opcode_retains_two_windows_and_source_DATA(self):
  blob=output_pressure_stream(records=4,path_bytes=None,alternate=True)+op(0x70)
  with tempfile.TemporaryDirectory() as temp:
   session=ReplaySession(messages=[('data',blob),('data',b'\0\xc0')]);events=[];out=Path(temp)/'out'
   result=asyncio.run(probe.run_capture(config(out),emit=events.append,session_factory=lambda *args:session))
   self.assertEqual(result['derivation_status'],'failed');self.assertEqual(result['counts']['data_payloads'],2)
   self.assertEqual(len(events),4)
   summary=json.loads((out/'native-summary.json').read_bytes())
   self.assertEqual(summary['decode_error']['code'],'opcode');self.assertEqual(summary['metrics']['error_code'],4)
   self.assertEqual(summary['decoded_target_counts']['windows'],2)

 def test_raw_persistence_failure_preserves_confirmed_native_prefix(self):
  source=PUBLIC/CASES[0][1]/'evidence';original=probe._Output.write_raw;calls=0
  def broken(self,seq,payload):
   nonlocal calls
   calls+=1
   if calls==12:raise OSError('injected raw disk failure')
   return original(self,seq,payload)
  with tempfile.TemporaryDirectory() as temp,patch.object(probe._Output,'write_raw',broken):
   result,session,events,first,consumer=asyncio.run(replay(source,Path(temp)/'raw',3040))
   self.assertEqual(result['capture_status'],'failed');self.assertGreater(len(events),0)
   self.assertLess(result['raw_bytes'],session.original['raw_bytes'])
   self.assertTrue(any(e['stage']=='persist_raw' for e in result['pipeline_errors']))

 def test_raw_bplist_mapping_notice_uses_control_decoder_not_Python_VM(self):
  from bpylist2 import archiver
  mapping={'mach_continuous':1,'since1970':1793665084.0,'numerator':125,'denominator':3}
  raw=archiver.archive(notice(mapping));blob=output_pressure_stream(records=2,path_bytes=None,alternate=True)
  with tempfile.TemporaryDirectory() as temp:
   session=ReplaySession(messages=[('data',raw),('data',blob)]);out=Path(temp)/'out'
   result=asyncio.run(probe.run_capture(config(out),emit=lambda event:None,session_factory=lambda *args:session))
   self.assertEqual(result['derivation_status'],'completed')
   summary=json.loads((out/'native-summary.json').read_bytes());window=summary['decoded_prefix_windows'][0]
   self.assertEqual(window['conditional_duration_seconds']['approximation'],1.0)
   self.assertEqual(result['time_mappings'][0]['values'],mapping)

 def test_summary_disk_failure_keeps_decode_event_and_ACK_states(self):
  source=PUBLIC/CASES[0][1]/'evidence';original=Path.open
  def broken(path,*args,**kw):
   if path.name=='native-summary.json' and args and args[0]=='xb':raise OSError('injected summary disk failure')
   return original(path,*args,**kw)
  with tempfile.TemporaryDirectory() as temp,patch.object(Path,'open',broken):
   result,session,events,first,consumer=asyncio.run(replay(source,Path(temp)/'summary',3040))
   self.assertEqual(result['status'],'failed');self.assertEqual(result['derivation_status'],'completed')
   self.assertEqual(result['native_derivation']['decode_status'],'completed')
   self.assertEqual(result['native_derivation']['summary_output_status'],'unconfirmed')
   self.assertNotIn('confirmed_summary_bytes',result['native_derivation']);self.assertGreater(len(events),0)

 def test_actual_native_event_batch_size_limit_reports_actual_and_keeps_prefix(self):
  first=output_pressure_stream(records=4,path_bytes=None,alternate=True)
  oversized=output_pressure_stream(records=2,path_bytes=8192,alternate=True,large_process=True)
  with tempfile.TemporaryDirectory() as temp:
   out=Path(temp)/'out';session=ReplaySession(messages=[('data',first),('data',oversized)]);events=[]
   result=asyncio.run(probe.run_capture(config(out),emit=events.append,session_factory=lambda *args:session))
   self.assertEqual(result['derivation_status'],'failed');self.assertEqual(len(events),4)
   error=next(x for x in result['pipeline_errors'] if x['code']=='event_size_budget')
   self.assertGreater(error['evidence']['event_bytes'],error['evidence']['event_limit'])
   self.assertEqual(error['evidence']['event_limit'],64*1024)

if __name__=='__main__':unittest.main()
