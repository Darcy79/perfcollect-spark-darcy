"""Offline Activity bytecode VM in C; Python owns confirmed input and frame semantics."""
from collections import Counter
import ctypes as ct
from dataclasses import dataclass, asdict
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[2]
DLL=ROOT/'native/activity_decoder/build/activity_decoder.dll'
U64=ct.c_uint64;U32=ct.c_uint32;PTR=ct.c_void_p
CONFIG_FIELDS=[(n,U64) for n in ('source_bytes','message_bytes','value_bytes','live_bytes')]+[(n,U32) for n in
 ('stack_nodes','tables','nodes','edges','depth','selected_rows','target_pid','selection')]
METRIC_NAMES=('input_bytes operations rows message_rows signpost_rows signpost_arg_rows selected_rows '
 'live_bytes peak_live_bytes live_nodes peak_nodes live_edges peak_edges peak_stack peak_tables peak_depth '
 'max_value_bytes carry_bytes peak_carry_bytes seq opcode_offset error_code error_actual error_limit').split()
class Config(ct.Structure):_fields_=CONFIG_FIELDS
class Metrics(ct.Structure):_fields_=[(n,U64) for n in METRIC_NAMES]
ROW=ct.CFUNCTYPE(ct.c_int,PTR,PTR,U32,ct.POINTER(PTR),U32)
ERRORS={1:'config',2:'native_memory',3:'input_bytes',4:'opcode',5:'stack',6:'table',7:'native_value',
 8:'depth',9:'nodes',10:'edges',11:'selected_rows',12:'cancelled',13:'truncated_opcode',14:'debug_reference',15:'integer_overflow'}

@dataclass(frozen=True)
class Capacity:
 """One source-derived offline profile; protocol table index remains eight bits."""
 source_bytes:int=16*1024**2
 message_bytes:int=1024**2
 value_bytes:int=16*1024**2
 live_bytes:int=64*1024**2
 stack_nodes:int=16384
 tables:int=256
 nodes:int=131072
 edges:int=262144
 depth:int=64
 selected_rows:int=8512
 def __post_init__(self):
  caps=dict(source_bytes=16*1024**2,message_bytes=1024**2,value_bytes=16*1024**2,live_bytes=128*1024**2,
            stack_nodes=65536,tables=256,nodes=1048576,edges=1048576,depth=64,selected_rows=65536)
  for key,cap in caps.items():
   value=getattr(self,key)
   if type(value) is not int or not 1<=value<=cap:raise ValueError('Invalid native '+key)
  if self.value_bytes>self.source_bytes or self.message_bytes>self.source_bytes:raise ValueError('Inconsistent native byte capacities')

class NativeError(Exception):
 def __init__(self,metrics,reason=None):
  self.code=ERRORS.get(metrics.get('error_code'),'native_error');self.stage='native_decode'
  self.evidence=metrics;super().__init__(reason or self.code)

class Decoder:
 def __init__(self,pid=0,*,selection=1,capacity=None,dll=None,on_row=None):
  self.capacity=capacity or Capacity();self.rows=[];self._callback_error=None;self.on_row=on_row
  self._row_base=0;self._materialized=0;self._python_budget=2*self.capacity.source_bytes
  self.lib=ct.CDLL(str(Path(DLL if dll is None else dll).resolve()))
  specs={
   'ad_abi_version':([],U32),'ad_create':([ct.POINTER(Config),PTR,PTR,ROW,PTR],PTR),
   'ad_destroy':([PTR],None),'ad_feed':([PTR,PTR,U64,U64],ct.c_int),'ad_finish':([PTR],ct.c_int),
   'ad_reset':([PTR],ct.c_int),'ad_cancel':([PTR],None),'ad_get_metrics':([PTR,ct.POINTER(Metrics)],None),
   'ad_kind':([PTR],U32),'ad_length':([PTR],U64),'ad_bytes':([PTR],PTR),
   'ad_child':([PTR,U64],PTR),'ad_table_name':([PTR,U32],PTR),'ad_table_columns':([PTR,U32],PTR)}
  for name,(args,result) in specs.items():fn=getattr(self.lib,name);fn.argtypes=args;fn.restype=result
  if self.lib.ad_abi_version()!=1:raise ValueError('Unsupported native ABI')
  if type(pid) is not int or not 0<=pid<2**31 or type(selection) is not int or selection not in (0,1,2):raise ValueError('Invalid selection')
  self._crt=ct.CDLL('ucrtbase' if __import__('os').name=='nt' else None)
  self._callback=ROW(self._row)
  config=Config(**asdict(self.capacity),target_pid=pid,selection=selection)
  self.vm=self.lib.ad_create(ct.byref(config),ct.cast(self._crt.malloc,PTR),ct.cast(self._crt.free,PTR),self._callback,None)
  if not self.vm:raise NativeError({'error_code':1},'Native configuration/allocation rejected')
 def metrics(self):
  value=Metrics();self.lib.ad_get_metrics(self.vm,ct.byref(value));return {n:getattr(value,n) for n in METRIC_NAMES}
 def _convert(self,pointer,memo,depth=0):
  if depth>self.capacity.depth:raise NativeError({'error_code':8},'Python materialization depth')
  if not pointer:return None,1
  if pointer in memo:return memo[pointer]
  kind=self.lib.ad_kind(pointer);n=self.lib.ad_length(pointer)
  if kind==1:value=ct.string_at(self.lib.ad_bytes(pointer),n);cost=n+64
  elif kind==2:
   value=[];cost=64+8*n
   for i in range(n):
    child,child_cost=self._convert(self.lib.ad_child(pointer,i),memo,depth+1);cost+=child_cost
    if cost>self._python_budget:raise NativeError({'error_code':2},'Expanded selected object budget')
    value.append(child)
  else:raise NativeError({'error_code':4},'Unknown native object kind')
  if cost>self._python_budget:raise NativeError({'error_code':2},'Expanded selected object budget')
  memo[pointer]=(value,cost);return value,cost
 def _row(self,user,vm,table,row,n):
  try:
   memo={};name,cost=self._convert(self.lib.ad_table_name(vm,table),memo)
   columns,col_cost=self._convert(self.lib.ad_table_columns(vm,table),memo);cost+=col_cost
   values=[]
   for i in range(n):
    value,amount=self._convert(row[i],memo);cost+=amount
    if self._materialized+cost>self._python_budget:raise NativeError({'error_code':2},'Selected Python materialization budget')
    values.append(value)
   self._materialized+=cost
   record={'table':name.split(b'\0',1)[0].decode(),'columns':[x.split(b'\0',1)[0].decode() for x in columns],
           'values':values,'metrics':self.metrics()}
   record['native_row_in_payload']=record['metrics']['rows']-self._row_base
   if self.on_row is None:self.rows.append(record)
   else:self.on_row(record)
   return 0
  except BaseException as exc:self._callback_error=exc;return 1
 def feed(self,blob,seq=1):
  if type(blob) is not bytes:raise TypeError('DATA bytes required')
  self._row_base=self.metrics()['rows']
  if not self.lib.ad_feed(self.vm,blob,len(blob),seq):
   if self._callback_error is not None:raise self._callback_error
   raise NativeError(self.metrics())
 def finish(self):
  if not self.lib.ad_finish(self.vm):raise NativeError(self.metrics())
 def reset(self):
  self.lib.ad_reset(self.vm);self.rows.clear();self._callback_error=None;self._materialized=0
 def cancel(self):self.lib.ad_cancel(self.vm)
 def close(self):
  if getattr(self,'vm',None):self.lib.ad_destroy(self.vm);self.vm=None
 def __enter__(self):return self
 def __exit__(self,*unused):self.close()

class FrameAccumulator:
 """Shared selected-row construction for offline and confirmed live derivation."""
 def __init__(self,on_event=None):
  self.records=[];self.arguments=[];self.metadata=[];self.tables={};self.omitted=Counter()
  self.mapping=None;self.ref=None;self.on_event=on_event
 def append(self,role,row):
  {'record':self.records,'argument':self.arguments,'metadata':self.metadata}[role].append(row)
  if self.on_event is not None:
   value={k:v for k,v in row.items() if k!='raw_scalar_items'}
   self.on_event({'schema':'native-frame-diagnostic-v1','role':role,'native':value,
    'target_pid_match':True,'lexical_frame_candidate':True,'app_fps':'not_proven'})
 def mapping_notice(self,value,seq):
  if value is not None:
   valid=all(type(value.get(k)) is int and 0<value[k]<=2**32-1 for k in ('numerator','denominator')) and type(value.get('mach_continuous')) is int and 0<=value['mach_continuous']<2**64
   self.mapping={**value,'index_seq':seq} if valid else None
   if not valid:self.omitted['invalid_time_mapping']+=1
 def selected(self,row):
  from . import frame_presented_stats as m
  from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
  records,arguments,metadata,tables,omitted=self.records,self.arguments,self.metadata,self.tables,self.omitted
  ref,mapping=self.ref,self.mapping;limits=m.Limits(scan_rows=65536)
  data=dict(zip(row['columns'],row['values']));name=m.text(data.get('signpost-name' if row['table']=='os-signpost-arg' else 'name'))
  fmt=m.text(data.get('format-string'));fmt_sha=m.sha(fmt.encode()) if fmt is not None else None
  ident=data.get('identifier');time=data.get('time');native_pid=m.pid_of(data.get('process'))
  if type(ident) is not bytes or len(ident)>64 or type(time) is not bytes or len(time)>64:raise m.StatsError('native_identity','Invalid identifier/time width')
  tables[row['table']]=row['columns']
  common={'pid':native_pid,'native_process_hash':m.sha(m.encode(m.raw(data.get('process')))),
   'native_thread_hash':m.sha(m.encode(m.raw(data.get('thread')))),'time_hex':time.hex(),'identifier_hex':ident.hex(),
   'format_sha256':fmt_sha,'signpost_name':name,'ref':dict(ref),
   'native_row':row['metrics']['signpost_rows']+row['metrics']['signpost_arg_rows'],
   'native_row_in_payload':row['native_row_in_payload'],'native_process':m.raw(data.get('process')),
   'native_thread':m.raw(data.get('thread')),'raw_time':m.raw(time),'identifier':m.raw(ident)}
  if row['table']=='os-signpost-arg':
   if name=='PresentedFrameStats':
    match=re.fullmatch(r'arg([0-9]{1,2})',m.text(data.get('name')) or '')
    if match is None or int(match[1])>28:omitted['unknown_argument_names']+=1
    elif len(arguments)>=limits.argument_rows:omitted['argument_rows']+=1
    else:self.append('argument',{**common,'argument_index':int(match[1]),'raw_value':m.raw(data.get('value'))})
   return
  path=m.text(data.get('process-image-path'));scope=m.raw(data.get('scope'));event=m.text(data.get('event-type'))
  raw_message=data.get('message');args=decode_message_arguments(raw_message)
  if name=='CAMetalLayerMetadata':
   if len(metadata)>=limits.metadata:omitted['metadata']+=1
   else:self.append('metadata',{**common,'path':path,'scope':scope,'event_type':event,'raw_arguments':args,'format_verified':fmt_sha==m.META_SHA,'format':fmt})
   return
  if len(records)>=limits.records:omitted['records']+=1;return
  scalar_items=[x for x in raw_message if m.text(x[0])!='narrative-text'];decoded=m.decode_core(fmt,args,scalar_items)
  self.append('record',{**common,'path':path,'process_image_path_raw':m.raw(data.get('process-image-path')),'scope':scope,
   'event_type':event,'native_tick':int.from_bytes(time,'little') if len(time)==8 else None,
   'time_mapping':dict(mapping) if mapping else None,'native_columns':row['columns'],'format':fmt,
   'raw_message':m.raw(raw_message),'raw_scalar_items':scalar_items,'native_scalar_items':len(scalar_items),
   'SDK_decoded_argument_count':len(args),'decoded':decoded,'core_fingerprint':m.sha(m.encode(decoded['fields'])),
   'actual_presentation_verified':False})


def capture_frame_stats(source,pid,*,capacity=None,dll=None):
 """Same target native rows/semantic helpers as the frozen frame analyzer.

 Only VM decoding/selection is native. Source watermarks and frame interpretation
 remain the existing Python implementations. Always retains a confirmed prefix.
 """
 from . import frame_presented_stats as m
 from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
 source=Path(source);before=m.hashes(source);records=[];arguments=[];metadata=[];tables={};omitted=Counter();mapping=None;ref=None
 error=None;metrics={};limits=m.Limits(scan_rows=65536)
 with m.reader_module() as reader:
  reader.verify_offline_sdk()
  manifest=reader._load_json(source/'manifest.json',1024**2,'manifest');prepared=reader._prepare_source(source,manifest,reader.Limits())
  collector=FrameAccumulator()
  records,arguments,metadata,tables,omitted=collector.records,collector.arguments,collector.metadata,collector.tables,collector.omitted
  with Decoder(pid,capacity=capacity,dll=dll,on_row=collector.selected) as decoder:
   try:
    with (source/'payloads.bin').open('rb') as stream:
     for entry in prepared['index']:
      if entry['kind']=='plist':
       value=entry.get('time_mapping')
       if value is not None:
        valid=all(type(value.get(k)) is int and 0<value[k]<=2**32-1 for k in ('numerator','denominator')) and type(value.get('mach_continuous')) is int and 0<=value['mach_continuous']<2**64
        mapping={**value,'index_seq':entry['seq']} if valid else None
        collector.mapping=mapping
        if not valid:omitted['invalid_time_mapping']+=1
       continue
      ref=entry['raw_ref'];stream.seek(ref['offset']);blob=stream.read(ref['length'])
      if len(blob)!=ref['length'] or m.sha(blob)!=ref['sha256']:raise m.StatsError('integrity_error','DATA SHA/range mismatch')
      if blob.startswith(b'bplist'):continue
      collector.ref=ref;decoder.feed(blob,ref['seq'])
    decoder.finish()
   except Exception as exc:
    error={'code':getattr(exc,'code','native_adapter_error'),'stage':getattr(exc,'stage','native_adapter'),
           'reason':str(exc)[:256],'evidence':getattr(exc,'evidence',{}),'ref':ref,'confirmed_target_prefix_retained':True}
   metrics=decoder.metrics()
 checks=m.attach_arguments(records,arguments);after=m.hashes(source)
 if before!=after:error={'code':'source_changed','stage':'integrity','confirmed_target_prefix_retained':True}
 windows=m.analyze_windows(records,limits)
 complete=error is None and bool(records) and not omitted and not checks['missing_duplicate_or_mismatch'] and all(
  r['decoded']['status']=='exact_core_fields' for r in records) and not windows['omitted_queue_records']
 return {'records':records,'native_argument_rows':arguments,'metadata':metadata,'window_analysis':windows,
  'status':'completed' if complete else 'coverage_insufficient','decode_status':'completed' if error is None else 'failed',
  'error':error,'metrics':metrics,'argument_checks':checks,'omitted':dict(omitted),'native_table_schemas':tables,
  'source_hashes_before':before,'source_hashes_after':after,'capture_status':manifest.get('capture_status'),
  'original_derivation_status':manifest.get('derivation_status'),'durability':prepared['durability'],
  'capacity':asdict(capacity or Capacity()),'provider':None,'actual_presented':'not_proven'}


class NativeDerivation:
 """Confirmed-ledger consumer shared by actual probe and offline replay.

 A feed failure returns its completed selected-row prefix first; the probe writes
 and ACKs that prefix before re-raising pending_error. No Python bytecode VM.
 """
 DLL_SHA='ff3b1fe6b7e38ff81055e101bca28914aa53b7b2ed411fdd29afae42274f7a27'
 C_SHA='747b1715d908ee59768a01e2c6d3421e7673fbd9b938c1bd768ee2bed4348348'
 H_SHA='29e7acd465b6b612f81f8269bf23d1de493ffe0155e71e8432ded8b5e2b98651'
 EVENT_BYTES=8*1024**2-512*1024
 SUMMARY_BYTES=448*1024
 MANIFEST_BYTES=64*1024
 def __init__(self,config,limits):
  from . import frame_presented_stats as m
  capacity=Capacity();declared=config.get('native_capacity',asdict(capacity))
  if type(declared) is not dict or any(type(v) is not int for v in declared.values()) or declared!=asdict(capacity):raise ValueError('native-frames-v1 requires the fixed accepted capacity profile')
  if limits.total_bytes>capacity.source_bytes or limits.message_bytes>capacity.message_bytes:
   raise ValueError('Source/native capacities disagree')
  dll=Path(config.get('native_dll',DLL)).resolve()
  if not dll.is_file() or dll.stat().st_size!=11776 or m.sha(dll.read_bytes())!=self.DLL_SHA:raise ValueError('Native DLL missing or SHA mismatch; no fallback')
  for name,digest in (('activity_decoder.c',self.C_SHA),('activity_decoder.h',self.H_SHA)):
   if m.sha((ROOT/'native/activity_decoder'/name).read_bytes())!=digest:raise ValueError('Native source SHA mismatch')
  with m.reader_module() as reader:reader.verify_offline_sdk()
  from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
  self.events=[];self.pending_error=None;self.finished=False;self.closed=False;self._snapshot=None
  self.collector=FrameAccumulator(self.events.append)
  self.decoder=Decoder(config['pid'],capacity=capacity,dll=dll,on_row=self.collector.selected)
  self.last_seq=0;self.decoded_events=0;self.raw_mapping_observed=None
  self.contract={'backend':'native-frames-v1','dll':str(dll),'dll_sha256':self.DLL_SHA,'abi':1,
   'native_adapter_sha256':m.sha(Path(__file__).read_bytes()),'c_source_sha256':self.C_SHA,'header_sha256':self.H_SHA,
   'activity_probe_sha256':m.sha(Path(__file__).with_name('activity_frame_probe.py').read_bytes()),
   'capacity':asdict(capacity),'source_messages':limits.messages,'source_bytes':limits.total_bytes,
   'source_index_bytes':limits.index_bytes,'source_duration_s':limits.duration_s,'overall_s':limits.overall_s,
   'source_DATA_bytes':limits.message_bytes,'selected_records':256,'selected_arguments':8192,'selected_metadata':64,
   'selected_Python_expansion_cost_bytes':2*capacity.source_bytes,
   'selected_typed_raw_rules':{'bytes':8192,'depth':8,'sequence_items':128,'identifier_and_time_bytes':64,
    'scope':'accepted closed FrameStats/argument/metadata interpretation, not a limit on other-process C VM values'},
   'event_batch_bytes':limits.event_batch_bytes,'event_batch_rows':limits.event_batch_rows,
   'event_bytes':min(limits.event_bytes,self.EVENT_BYTES),'summary_bytes':self.SUMMARY_BYTES,
   'manifest_bytes':self.MANIFEST_BYTES,'total_derived_bytes_ceiling':8*1024**2,
   'legacy_whole_device_rows_limit_applies':False,'fallback':False,'actual_presented':'not_proven'}
 def feed_confirmed(self,current,payload):
  if self.finished or self.pending_error is not None:raise RuntimeError('Native consumer already stopped')
  self.events=[];self.collector.on_event=self.events.append;self.last_seq=current['seq'];self.raw_mapping_observed=None
  try:
   if current['kind']=='plist':self.collector.mapping_notice(current.get('time_mapping'),current['seq'])
   elif payload.startswith(b'bplist'):
    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
    values=_parse_time_mapping(payload)
    if values is not None:
     self.raw_mapping_observed=dict(zip(('mach_continuous','since1970','numerator','denominator'),values))
     self.collector.mapping_notice(self.raw_mapping_observed,current['seq'])
   else:self.collector.ref=current['raw_ref'];self.decoder.feed(payload,current['seq'])
  except Exception as exc:
   import time
   exc._probe_observed_ns=time.monotonic_ns();exc._probe_observed_perf_ns=time.perf_counter_ns()
   self.pending_error=exc
  self.decoded_events+=len(self.events)
  return self.events
 def check_error(self):
  if self.pending_error is not None:raise self.pending_error
 def finish(self):
  self.check_error()
  try:self.decoder.finish();self.finished=True
  except Exception as exc:self.pending_error=exc;raise
 def snapshot(self):
  from . import frame_presented_stats as m
  if self._snapshot is None:
   c=self.collector;checks=m.attach_arguments(c.records,c.arguments);windows=m.analyze_windows(c.records,m.Limits(scan_rows=65536))
   complete=self.finished and self.pending_error is None and bool(c.records) and not c.omitted and not checks['missing_duplicate_or_mismatch'] and all(
    r['decoded']['status']=='exact_core_fields' for r in c.records) and not windows['omitted_queue_records']
   self._snapshot={'records':c.records,'native_argument_rows':c.arguments,'metadata':c.metadata,'window_analysis':windows,
    'coverage':'completed' if complete else 'prefix_or_insufficient','argument_checks':checks,'omitted':dict(c.omitted)}
  return self._snapshot
 def finalize(self,output,manifest):
  from . import frame_presented_stats as m
  import os
  pipeline_started=manifest.get('derivation_status') not in (None,'not_started')
  if pipeline_started and not self.finished and self.pending_error is None and self.last_seq==manifest.get('durability',{}).get('confirmed_source_messages'):
   try:self.finish()
   except Exception:pass # Specific pending error retained, never relabel output failure.
  view=self.snapshot();metrics=self.decoder.metrics()
  state='not_started' if not pipeline_started else ('completed' if self.finished else ('failed' if self.pending_error is not None else 'interrupted_after_prefix'))
  summary={'schema':'native-frame-derivation-summary-v1','decode_status':state,'semantic_coverage':view['coverage'],
   'decoded_target_counts':{'records':len(view['records']),'arguments':len(view['native_argument_rows']),
    'metadata':len(view['metadata']),'windows':len(view['window_analysis']['windows'])},
   'decoded_selected_events':self.decoded_events,'last_native_consumer_seq':self.last_seq,
   'committed_event_rows':manifest['counts']['rows'],'ACKed_event_rows':manifest['counts'].get('emitted_rows',0),
   'committed_event_bytes':output.event_offset,'decoded_prefix_windows':list(view['window_analysis']['windows']),
   'window_scope':'decoded prefix; not necessarily output-committed/ACKed prefix',
   'metrics':metrics,'argument_checks':view['argument_checks'],'omitted':view['omitted'],
   'contract':self.contract,'actual_presented':'not_proven','loss_or_drop':'unknown'}
  if not pipeline_started:summary['source_start_error']=manifest.get('error')
  if self.pending_error is not None:
   summary['decode_error']={'code':getattr(self.pending_error,'code','native_adapter_error'),
    'reason':str(self.pending_error)[:256],'stage':getattr(self.pending_error,'stage','native_adapter')}
  omitted=0
  while len(m.encode(summary))>self.SUMMARY_BYTES and summary['decoded_prefix_windows']:
   summary['decoded_prefix_windows'].pop();omitted+=1;summary['summary_windows_omitted']=omitted
  raw=m.encode(summary)
  if len(raw)>self.SUMMARY_BYTES:raise ValueError('Native mandatory summary budget exceeded')
  manifest['native_derivation']={'decode_status':state,'semantic_coverage':view['coverage'],
   'summary_file':'native-summary.json','summary_output_status':'unconfirmed',
   'decoded_selected_events':self.decoded_events,'committed_event_rows':manifest['counts']['rows'],
   'ACKed_event_rows':manifest['counts'].get('emitted_rows',0),'last_native_consumer_seq':self.last_seq,
   'output_status':manifest.get('derivation_status','not_started'),'actual_presented':'not_proven'}
  path=output.output/'native-summary.json'
  with path.open('xb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
  manifest['native_derivation'].update(summary_output_status='confirmed',confirmed_summary_bytes=len(raw),summary_sha256=m.sha(raw))
 def close(self):
  if not self.closed:self.decoder.close();self.closed=True
