"""Read process-sourced aggregate signposts and native argument tables, never certify FPS."""
from collections import Counter,defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import sys
import types

SCHEMA='perfcollectios-presented-stats-v1'
READER_PATH=Path(__file__).with_name('activity_frame_evidence.py')
READER_SHA='11f8145cccb4ba707992f7696a035439c7a22ae8c45d0ab0fd0bac46ee6f340e'
FORMAT_SHA='7e055ae0ca7ef7ecd2f5e22139bec1b5c8d2088f3c16c98b20e73c7cb7a27bcd'
META_SHA='8f25a1f059aba56921a79bf151c7931da6742fd8b85523d5cabf685fe96a76c9'
FIELDS=[('Frames','count')]+[(group,measure) for group in ('TotalEndToEndWalltime','CPUEndToEndWalltime',
 'GPUEndToEndWalltime','TotalOnGPUWalltime','GPUDoneToCompletedWalltime') for measure in ('average','min','max','stddev')]+[
 ('FrameCommandBuffers','count'),('PresentedFrameIntervals','count')]+[('TimeOnGlass',m) for m in ('average','min','max','stddev')]
COUNT_INDICES={0,21,22}


class StatsError(Exception):
 def __init__(self,code,reason):super().__init__(reason);self.code=code


@dataclass(frozen=True)
class Limits:
 scan_rows:int=32768
 records:int=256
 argument_rows:int=8192
 metadata:int=64
 queues:int=64
 output_bytes:int=8*1024**2
 reserve_bytes:int=512*1024
 def __post_init__(self):
  for key,cap,low in [('scan_rows',65536,1),('records',256,1),('argument_rows',8192,1),('metadata',64,1),('queues',64,1),
   ('output_bytes',8*1024**2,4096),('reserve_bytes',512*1024,4096)]:
   value=getattr(self,key)
   if type(value) is not int or not low<=value<=cap:raise ValueError('Invalid '+key)
  if self.reserve_bytes>self.output_bytes:raise ValueError('Invalid reserve')


@dataclass(frozen=True)
class OfflineParserLimits:
 """Explicit offline-only adapter; never mutate the frozen reader's Limits."""
 parser_string_bytes:int=32768
 parser_stack:int=8192
 parser_tables:int=256
 message_bytes:int=1024**2
 def __post_init__(self):
  for key,allowed in (('parser_string_bytes',(8192,32768)),('parser_stack',(8192,)),
                      ('parser_tables',(256,)),('message_bytes',(1024**2,))):
   value=getattr(self,key)
   if type(value) is not int or value not in allowed:raise ValueError('Invalid offline parser '+key)


def parser_limits(reader,profile):
 if profile=='default':return reader.Limits()
 if profile=='value-32k':return OfflineParserLimits()
 raise ValueError('Unknown offline parser profile')


def error_summary(exc,reader):
 known=isinstance(exc,StatsError) or (reader is not None and isinstance(exc,reader.EvidenceError))
 result={'code':str(getattr(exc,'code','offline_error'))[:64],'type':type(exc).__name__[:64],
         'message':str(exc)[:256] if known else 'Offline parsing stopped'}
 if reader is not None and isinstance(exc,reader.EvidenceError):
  result['reason']=exc.reason[:256];result['stage']=exc.stage[:64]
  # The pinned reader emits numeric budget/range evidence; never copy raw values.
  evidence=exc.evidence if type(exc.evidence) is dict else {}
  result['evidence']={k:v for k,v in list(evidence.items())[:16]
                      if type(k) is str and len(k)<=64 and type(v) in (int,bool) and
                      (type(v) is bool or abs(v)<2**128)}
  result['evidence_fields_omitted']=len(evidence)-len(result['evidence'])
  context=getattr(exc,'offline_context',None)
  if context is not None:result['offline_context']=context
 return result


def encode(v):return (json.dumps(v,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')
def sha(v):return hashlib.sha256(v).hexdigest()
def ratio(v):
 f=Fraction(v)
 try:approximation=float(f)
 except OverflowError:approximation=None
 return {'numerator':f.numerator,'denominator':f.denominator,'approximation':approximation}
def hashes(source):
 result={}
 for name in ('manifest.json','payloads.bin','payloads.jsonl','events.jsonl'):
  h=hashlib.sha256()
  with (source/name).open('rb') as stream:
   for blob in iter(lambda:stream.read(65536),b''):h.update(blob)
  result[name]=h.hexdigest()
 return result


@contextmanager
def reader_module():
 with READER_PATH.open('rb') as stream:raw=stream.read(256*1024+1)
 if len(raw)>256*1024 or sha(raw)!=READER_SHA:raise StatsError('reader_integrity','Fixed reader differs')
 name='perfcollectios._presented_stats_reader';old=sys.modules.get(name)
 module=types.ModuleType(name);module.__file__=str(READER_PATH);sys.modules[name]=module
 try:
  exec(compile(raw,str(READER_PATH),'exec'),module.__dict__);yield module
 finally:
  if old is None:sys.modules.pop(name,None)
  else:sys.modules[name]=old


def describe():
 return {'schema':SCHEMA,'mode':'describe','sdk_imported':False,'device_operations':False,'reader_sha256':READER_SHA,
  'format_sha256':FORMAT_SHA,'limits':vars(Limits()),'app_fps':'not_proven','actual_presentation_verified':False,
  'scan_domain':'os-signpost and os-signpost-arg rows, not supporting os-log/arg row bodies'}


def raw(v,depth=0):
 if depth>8:raise StatsError('native_budget','Native depth exceeded')
 if type(v) is bytes:
  if len(v)>8192:raise StatsError('native_budget','Native bytes exceeded')
  return {'type':'bytes','length':len(v),'hex':v.hex()}
 if v is None or type(v) in (str,int,bool):return {'type':type(v).__name__,'value':v}
 if type(v) in (list,tuple) and len(v)<=128:return {'type':type(v).__name__,'items':[raw(x,depth+1) for x in v]}
 raise StatsError('native_type','Unexpected native type')


def text(v):
 if type(v) is bytes:
  try:return v.rstrip(b'\0').decode('utf-8')
  except UnicodeDecodeError:return None
 return v if type(v) is str else None


def pid_of(v):
 if type(v) not in (list,tuple) or not v or type(v[0]) is not bytes or not 0<len(v[0])<=8:return None
 return int.from_bytes(v[0],'little')


def scalar_item(item):
 if type(item) not in (list,tuple) or len(item)!=2 or type(item[0]) is not bytes or type(item[1]) is not bytes:
  raise StatsError('argument_type','Expected native typed scalar bytes')
 kind=text(item[0]);data=item[1]
 if not 0<len(data)<=9 or (len(data)>8 and data[8:]!=b'\0'):raise StatsError('argument_width','Scalar width/padding unsupported')
 bits=data[:8].ljust(8,b'\0')
 if kind=='fixed-decimal':
  value=struct.unpack('<d',bits)[0]
  if not math.isfinite(value):raise StatsError('nonfinite','Nonfinite aggregate value')
 elif kind in ('uint64','uint64-hex-lowercase','uint64-hex-uppercase'):value=int.from_bytes(bits,'little')
 else:raise StatsError('argument_type','Native scalar type is not numeric')
 return {'sdk_type':kind,'native_type_bytes':raw(item[0]),'native_data_bytes':raw(data),
  'bits64_le':bits.hex(),'value':value}


def decode_core(fmt,args,items):
 if type(fmt) is not str or sha(fmt.encode())!=FORMAT_SHA:return {'status':'unknown_format','fields':[]}
 if type(args) is not list or len(args) not in (27,29) or len(items)!=len(args):return {'status':'argument_count_mismatch','fields':[]}
 result=[]
 for index,(arg,item) in enumerate(zip(args,items)):
  if type(arg) is not dict or set(arg)!= {'type','value'}:return {'status':'argument_type_mismatch','fields':[]}
  try:value=scalar_item(item)
  except StatsError as exc:return {'status':exc.code,'fields':[]}
  integer=index in COUNT_INDICES or index>=27
  if integer:
   valid=arg['type'] in ('uint64','uint64-hex-lowercase','uint64-hex-uppercase') and type(arg['value']) is int and 0<=arg['value']<(1<<(32 if index<27 else 64))
  else:valid=arg['type']=='fixed-decimal' and type(arg['value']) is float and math.isfinite(arg['value'])
  if not valid or value['sdk_type']!=arg['type'] or value['value']!=arg['value']:return {'status':'argument_type_mismatch','fields':[]}
  if not integer and struct.pack('<d',arg['value']).hex()!=value['bits64_le']:return {'status':'argument_bits_mismatch','fields':[]}
  field,measure=FIELDS[index] if index<27 else (('begin_time' if index==27 else 'end_time'),'explicit_argument')
  result.append({'field':field,'measure':measure,'argument_index':index,**value})
 return {'status':'exact_core_fields','fields':result[:27],'format_conversion_count':29,'core_argument_count':27,
  'explicit_tail_arguments':result[27:],'tail_presence':'provided_both' if len(result)==29 else 'absent_not_zero'}


def window_group(row):
 return (row['pid'],row['path'],row['scope']['hex'] if row['scope'].get('type')=='bytes' else None,
  row['identifier']['hex'] if row['identifier'].get('type')=='bytes' else None,row['format_sha256'])


def join_key(row):
 return tuple(row[k] for k in ('native_process_hash','native_thread_hash','time_hex','identifier_hex','format_sha256','signpost_name'))


def attach_arguments(records,argument_rows):
 index=defaultdict(list);main_keys=Counter(join_key(row) for row in records)
 for row in argument_rows:index[join_key(row)].append(row)
 matched=0;bad=0
 for record in records:
  rows=index.get(join_key(record),[]);by_index=defaultdict(list)
  for row in rows:by_index[row['argument_index']].append(row)
  checks=[]
  for i,item in enumerate(record['raw_scalar_items']):
   hits=by_index.get(i,[])
   exact=main_keys[join_key(record)]==1 and len(hits)==1 and hits[0]['raw_value']==raw([item])
   checks.append({'index':i,'matches':len(hits),'main_records_for_join_key':main_keys[join_key(record)],'exact_raw_match':exact,
     'argument_row_ref':hits[0]['ref'] if len(hits)==1 else None,
     'native_argument_row':hits[0]['native_row'] if len(hits)==1 else None})
   matched+=exact;bad+=not exact
  record['native_argument_checks']=checks
  record['argument_table_indices']=sorted(by_index)
  record['argument_table_tail_present']=27 in by_index or 28 in by_index
  record.pop('raw_scalar_items')
 return {'exact_matches':matched,'missing_duplicate_or_mismatch':bad,
         'rows_checked':len(argument_rows),'tail_argument_rows_observed':sum(r['argument_index']>=27 for r in argument_rows)}


def analyze_windows(records,limits):
 groups=defaultdict(list);omitted=0
 for row in records:
  if row['decoded']['status']!='exact_core_fields':continue
  if not row.get('path') or row['scope'].get('type')!='bytes' or not row['scope'].get('length') or not row['identifier'].get('length'):
   omitted+=1;continue
  key=window_group(row)
  if key not in groups and len(groups)>=limits.queues:omitted+=1;continue
  groups[key].append(row)
 windows=[];diagnostics=[]
 for key,rows in groups.items():
  pending=None;ambiguous=False;counts=Counter();previous=None;seen=set();last_counts=None;sums=Counter()
  for row in rows:
   event=row['event_type']
   if event=='Begin':
    if pending is not None:counts['nested_or_duplicate_begin']+=1;ambiguous=True
    pending=row;continue
   if event!='End':counts['unsupported_event_type']+=1;continue
   if pending is None:counts['left_boundary_or_orphan_end']+=1;continue
   if ambiguous:counts['ambiguous_pair_not_selected']+=1;pending=None;ambiguous=False;continue
   begin=pending;pending=None
   start,end=begin['native_tick'],row['native_tick'];same=begin['core_fingerprint']==row['core_fingerprint']
   values={f['field']:f['value'] for f in row['decoded']['fields'] if f['measure']=='count'}
   mean=next(f['value'] for f in row['decoded']['fields'] if f['field']=='TimeOnGlass' and f['measure']=='average')
   window={'begin_ref':begin['ref'],'end_ref':row['ref'],'begin_row':begin['native_row'],'end_row':row['native_row'],
    'emitter_group':list(key),'native_begin':start,'native_end':end,'core_values_bitwise_equal':same,
    'end_counts':values,'begin_counts':{f['field']:f['value'] for f in begin['decoded']['fields'] if f['measure']=='count'},
    'TimeOnGlass_average_raw':ratio(Fraction(mean)),'actual_presentation_verified':False}
   counts['paired_windows']+=1;counts['duplicate_core_begin_end']+=same
   counts['zero_Frames']+=values['Frames']==0
   if start is not None and end is not None:
    duration=end-start;window['native_duration']=duration
    counts['nonpositive_native_windows']+=duration<=0
    if (start,end) in seen:counts['duplicate_native_windows']+=1
    seen.add((start,end))
    if previous is not None:
     gap=start-previous;window['gap_from_previous_end']=gap
     counts['overlapping_encoded_windows']+=gap<0;counts['adjacent_plus_one_native_tick']+=gap==1
    previous=end
    mapping=begin['time_mapping']
    if mapping is not None and mapping==row['time_mapping'] and duration>0:
     seconds=Fraction(duration*mapping['numerator'],mapping['denominator']*10**9)
     window['conditional_duration_seconds']=ratio(seconds)
     window['conversion_assumption']='native row time shares the clock/timebase of the observed Activity Time Mapping; not a generator/presentation certification'
     window['conditional_Frames_per_second_candidate']=ratio(Fraction(values['Frames'])/seconds) if same else None
     window['TimeOnGlass_count_product_minus_window_ms']=ratio(Fraction(values['PresentedFrameIntervals'])*Fraction(mean)-seconds*1000)
     window['begin_minus_mapping_anchor_native_ticks']=start-mapping['mach_continuous']
    else:window['conditional_duration_seconds']=None
   window['inverse_TimeOnGlass_average_candidate']=ratio(Fraction(1000)/Fraction(mean)) if mean>0 else None
   if last_counts is not None:
    for name,value in values.items():counts[name+'_decreases_between_windows']+=value<last_counts[name]
   last_counts=values;windows.append(window)
   sums.update(values)
  if pending is not None:counts['right_boundary_unclosed_begin']+=1
  decreases=sum(counts[name+'_decreases_between_windows'] for name in ('Frames','FrameCommandBuffers','PresentedFrameIntervals'))
  diagnostics.append({'emitter_group':list(key),'counts':dict(counts),'raw_sum_paired_end_counts_not_unique_frame_count':dict(sums),
   'hypotheses':{
    'every_Begin_End_row_is_independent_count_contribution':'refuted' if counts['duplicate_core_begin_end'] else 'insufficient',
    'flat_disjoint_encoded_windows':'compatible_not_certified' if counts['paired_windows'] and not any(counts[k] for k in
      ('nested_or_duplicate_begin','ambiguous_pair_not_selected','left_boundary_or_orphan_end','right_boundary_unclosed_begin',
       'nonpositive_native_windows','overlapping_encoded_windows','duplicate_native_windows')) else 'insufficient_or_counterexample',
    'overlapping_encoded_rolling_windows':'refuted_for_encoded_boundaries_only' if counts['paired_windows']>1 and not counts['overlapping_encoded_windows'] else 'insufficient_or_overlap_observed',
    'monotonic_cumulative_counts_without_reset':'refuted' if decreases else 'not_refuted_not_proven',
    'all_rows_repeat_same_encoded_window':'refuted' if len(seen)>1 else 'insufficient',
    'hidden_statistical_populations_are_disjoint':'unknown'}})
 return {'windows':windows,'groups':diagnostics,'omitted_queue_records':omitted,'interpretation':{
  'window_source':'native Begin/End event_type and raw time, not fabricated trailing format arguments',
  'flat_disjoint_intervals':'inspect per-group exact overlap/gap counters; does not certify disjoint statistical populations',
  'cumulative_no_reset':'any count decrease refutes this narrow model, not cumulative-with-resets',
  'duplicate_rows':'identical Begin/End core values are one interval observation, not two independent count contributions',
  'actual_presentation':'unknown; aggregation labels and frame-on-glass text are not an independently verified definition',
  'capture_clipping':'native windows may precede Time Mapping anchor; no proven device capture start/end bounds',
  'P95_Jank_or_frame_order':'not_reconstructable_from_these_aggregates'}}


def capture_raw(source,pid,reader,limits,*,parser_profile='default'):
 manifest=reader._load_json(source/'manifest.json',1024**2,'manifest');prepared=reader._prepare_source(source,manifest,reader.Limits())
 parser=reader._SDKReplayParser(parser_limits(reader,parser_profile));tap=parser.tap;original=tap._handle_end_row
 from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
 records=[];arguments=[];metadata=[];tables={};counts=Counter();mapping=None;ref=None;native_in_payload=0;omitted=Counter()
 def inspect(this,word):
  nonlocal native_in_payload
  counts['SDK_native_flush_callbacks']+=1;native_in_payload+=1
  table=this.tables[word&255]
  if table.name not in ('os-signpost','os-signpost-arg'):return original(word)
  if counts['scanned_signpost_rows']>=limits.scan_rows:raise StatsError('scan_budget','Signpost/signpost-arg scan quota reached')
  counts['scanned_signpost_rows']+=1;counts[table.name]+=1
  columns=list(table.columns)
  if table.name not in tables:tables[table.name]=columns
  elif tables[table.name]!=columns:raise StatsError('table_schema','Native table columns changed')
  values=list(this.stack[-len(columns):]);data=dict(zip(columns,values));native_pid=pid_of(data.get('process'))
  name=text(data.get('signpost-name' if table.name=='os-signpost-arg' else 'name'))
  if native_pid!=pid or name not in ('PresentedFrameStats','CAMetalLayerMetadata'):return original(word)
  fmt=text(data.get('format-string'));fmt_sha=sha(fmt.encode()) if fmt is not None else None
  ident=data.get('identifier');time=data.get('time')
  if type(ident) is not bytes or len(ident)>64 or type(time) is not bytes or len(time)>64:raise StatsError('native_identity','Invalid identifier/time width')
  common={'pid':native_pid,'native_process_hash':sha(encode(raw(data.get('process')))),
   'native_thread_hash':sha(encode(raw(data.get('thread')))),'time_hex':time.hex(),'identifier_hex':ident.hex(),
   'format_sha256':fmt_sha,'signpost_name':name,'ref':dict(ref),'native_row':counts['scanned_signpost_rows'],
   'native_row_in_payload':native_in_payload,'native_process':raw(data.get('process')),'native_thread':raw(data.get('thread')),
   'raw_time':raw(time),'identifier':raw(ident)}
  if table.name=='os-signpost-arg':
   if name=='PresentedFrameStats':
    index=text(data.get('name'));match=re.fullmatch(r'arg([0-9]{1,2})',index or '')
    if match is None or int(match[1])>28:omitted['unknown_argument_names']+=1
    elif len(arguments)>=limits.argument_rows:omitted['argument_rows']+=1
    else:arguments.append({**common,'argument_index':int(match[1]),'raw_value':raw(data.get('value'))})
   return original(word)
  event=text(data.get('event-type'));path=text(data.get('process-image-path'));scope=raw(data.get('scope'))
  raw_message=data.get('message');result=original(word)
  args=decode_message_arguments(raw_message)
  if name=='CAMetalLayerMetadata':
   if len(metadata)>=limits.metadata:omitted['metadata']+=1
   else:metadata.append({**common,'path':path,'scope':scope,'event_type':event,'raw_arguments':args,
    'format_verified':fmt_sha==META_SHA,'format':fmt})
   return result
  if len(records)>=limits.records:omitted['records']+=1;return result
  scalar_items=[item for item in raw_message if text(item[0])!='narrative-text']
  decoded=decode_core(fmt,args,scalar_items)
  row={**common,'path':path,'process_image_path_raw':raw(data.get('process-image-path')),'scope':scope,'event_type':event,
   'native_tick':int.from_bytes(time,'little') if len(time)==8 else None,'time_mapping':dict(mapping) if mapping else None,
   'native_columns':columns,'format':fmt,'raw_message':raw(raw_message),'raw_scalar_items':scalar_items,
   'native_scalar_items':len(scalar_items),'SDK_decoded_argument_count':len(args),'decoded':decoded,
   'core_fingerprint':sha(encode(decoded['fields'])),'actual_presentation_verified':False}
  records.append(row);return result
 tap._handle_end_row=types.MethodType(inspect,tap)
 stopped=False
 try:
  with (source/'payloads.bin').open('rb') as stream:
   for entry in prepared['index']:
    if entry['kind']=='plist':
     value=entry.get('time_mapping')
     if value is not None:
      valid=all(type(value.get(k)) is int and 0<value[k]<=2**32-1 for k in ('numerator','denominator')) and type(value.get('mach_continuous')) is int and 0<=value['mach_continuous']<2**64
      mapping={**value,'index_seq':entry['seq']} if valid else None
      if not valid:omitted['invalid_time_mapping']+=1
     continue
    ref=entry['raw_ref'];native_in_payload=0;stream.seek(ref['offset']);blob=stream.read(ref['length'])
    if len(blob)!=ref['length'] or sha(blob)!=ref['sha256']:raise StatsError('integrity_error','DATA SHA/range mismatch')
    if blob.startswith(b'bplist'):continue
    carry_before=len(tap._carry)
    try:
     for unused,native in parser.feed(blob):counts['SDK_yielded_message_rows']+=1
    except reader.EvidenceError as exc:
     exc.offline_context={'ref':{k:ref[k] for k in ('seq','offset','length','sha256')},'carry_before_feed_bytes':carry_before,
                          'parser_offset_after_opcode':tap._message.tell(),
                          'offset_domain':'carry_plus_current_DATA_not_field_byte_range'}
     raise
 except StatsError as exc:
  if exc.code!='scan_budget':raise
  omitted['scan_budget']+=1;stopped=True
 finally:tap.__dict__.pop('_handle_end_row',None)
 checks=attach_arguments(records,arguments)
 counts['PresentedFrameStats']=len(records);counts['native_argument_rows']=len(arguments)
 return records,arguments,metadata,{'counts':dict(counts),'omitted':dict(omitted),'argument_checks':checks,
  'native_table_schemas':tables,'capture_status':manifest.get('capture_status'),'original_derivation_status':manifest.get('derivation_status'),
  'durability':prepared['durability'],'parser_provider':None,'carry_bytes':len(tap._carry),'parse_stopped_mid_payload':stopped}


def analyze(source,target_pid,output,*,limits=None,parser_profile='default'):
 limits=limits or Limits()
 if parser_profile not in ('default','value-32k'):raise ValueError('Unknown offline parser profile')
 if type(target_pid) is not int or not 0<target_pid<2**31:raise ValueError('Positive target PID required')
 source,output=Path(source).resolve(),Path(output).resolve()
 if output.exists() or source==output or source in output.parents:raise ValueError('Exclusive output outside input required')
 output.mkdir(parents=True,exist_ok=False)
 report={**describe(),'mode':'analyze','target_pid':target_pid,'analysis_status':'running','limits':vars(limits)}
 if parser_profile!='default':report['offline_parser_profile']={'name':parser_profile,'limits':vars(OfflineParserLimits())}
 before=None;detail={};reader=None
 try:
  before=hashes(source);report['source_hashes_before']=before
  with reader_module() as reader:
   records,args,metadata,status=capture_raw(source,target_pid,reader,limits,**({'parser_profile':parser_profile} if parser_profile!='default' else {}))
  report.update(sdk_imported=True,source_status=status,source_capture_status=status['capture_status'],original_derivation_status=status['original_derivation_status'])
  detail={'records':records,'native_argument_rows':args,'metadata':metadata,'window_analysis':analyze_windows(records,limits)}
  detail['metadata_association']=[{'emitter_group':list(key),'metadata_record_indices':[i for i,item in enumerate(metadata)
    if item['format_verified'] and item['pid']==key[0] and item['path']==key[1] and item['scope'].get('hex')==key[2] and item['identifier'].get('hex')==key[3]],
    'meaning':'same PID/path/scope and complete identifier with observed Shared Image Queue ID declaration; no process-instance/lifecycle/presentation certification'}
    for key in {window_group(row) for row in records}]
  report['counts']={'records':len(records),'argument_rows':len(args),'metadata':len(metadata),'windows':len(detail['window_analysis']['windows'])}
  report['process_sourced_aggregate_observation']=bool(records)
  report['native_interval_pairs_observed']=bool(detail['window_analysis']['windows'])
  report['analysis_status']='completed' if records and not status['omitted'] and not status['argument_checks']['missing_duplicate_or_mismatch'] and all(r['decoded']['status']=='exact_core_fields' for r in records) and not detail['window_analysis']['omitted_queue_records'] else 'coverage_insufficient'
 except Exception as exc:
  report['analysis_status']='error';report['error']=error_summary(exc,reader)
 finally:
  try:
   after=hashes(source);report['source_hashes_after']=after;report['source_files_unchanged']=before is not None and before==after
   if before is not None and before!=after:report['analysis_status']='error';report['error']={'code':'source_changed'}
  except OSError:report['source_files_unchanged']=False;report['analysis_status']='error'
 try:raw_detail=encode(detail)
 except (TypeError,ValueError):
  raw_detail=b'';report['analysis_status']='error';report['error']={'code':'output_encoding','message':'Details contain an unsupported serialized value'}
 if len(raw_detail)>limits.output_bytes-limits.reserve_bytes:
  raw_detail=b'';report['details_omitted']=True
  if report['analysis_status']!='error':report['analysis_status']='coverage_insufficient'
 with (output/'stats.json').open('xb') as stream:stream.write(raw_detail)
 report['detail_file']={'bytes':len(raw_detail),'sha256':sha(raw_detail),'file':'stats.json'}
 out=encode(report)
 if len(out)>limits.reserve_bytes:
  report={k:report.get(k) for k in ('schema','analysis_status','error','target_pid','counts','source_hashes_before','source_hashes_after',
   'source_files_unchanged','source_capture_status','original_derivation_status','detail_file','app_fps','actual_presentation_verified')};report['summary_only']=True;out=encode(report)
 if len(out)>limits.reserve_bytes:raise StatsError('summary_budget','Mandatory summary exceeds reserve')
 with (output/'report.json').open('xb') as stream:stream.write(out)
 return report
