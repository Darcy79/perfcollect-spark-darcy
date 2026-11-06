"""Finite raw-evidence counterexamples; equality never certifies App presentation."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import types

SCHEMA='perfcollectios-frame-ownership-audit-v1'
READER_PATH=Path(__file__).with_name('activity_frame_evidence.py')
READER_SHA='11f8145cccb4ba707992f7696a035439c7a22ae8c45d0ab0fd0bac46ee6f340e'
PROFILE='observed-ios26.6.1-23G83-20261030'
# Full observed format digest + exact symbols + argument count/type/domain. No Kimi parser.
SPECS={
 'DrawableLifetime':('com.apple.coreanimation','CAMetalLayer.Stalls','9a7eb9de3b8f9c1ac5cda2d78a043b26a21b70dcd4e6f805d9ac8e5c223c0298',
   [('surfaceID','u32'),('timePresentCalled','u64'),('targetTimestamp','u64'),('targetSamplingTimestamp','u64'),('targetPresentationTimestamp','u64'),('preferredLatency','float')]),
 'ClientDrawable':('com.apple.coreanimation','CAMetalLayer','1855284c1e7268b7d7b37163c18c2fb0ca66dc908d0244b606ed87913e9a38b6',
   [('surfaceID','u32'),('delay','float'),('flags','u32')]),
 'ImageQueueInsert':('com.apple.coreanimation','CAImageQueue','1b3bf3e8257495b752367b41cf8f2bc09092aa96596a32f4d55e0cafa11b4e16',
   [('surfaceID','u32'),('time','float'),('sampleGeneration','u32'),('flags','u32')]),
 'ImageQueueSample':('com.apple.coreanimation','CAImageQueue','96f50cb4d20b0be5bf963d8b3a8e116e3a4f67cf7fd5d4184e18afec2ddacc61',
   [('surfaceID','u32'),('serverSamplingTime','float'),('updateSeed','u32'),('queueGeneration','u32')]+
   [(f'sample{i}{suffix}',kind) for i in range(3) for suffix,kind in [('Surface','u32'),('State','u8')]]),
 'FrameUpdate':('com.apple.coreanimation','IOMFBServer','e2c253a23e3ed2b39c99fcb9a904185c826f033c079ff88d5f3e06eaa8d55923',
   [(n,'data' if n=='contributors' else 'u32' if n=='FrameReady' else 'u64') for n in
    ('base_mct','args1','args2','contributors','FrameLifetimeInterval','FrameRender','FrameReady','FramePrevious','FrameProcess')]),
 'CAMetalLayerMetadata':('com.apple.FramePacing','FrameStats','8f25a1f059aba56921a79bf151c7931da6742fd8b85523d5cabf685fe96a76c9',
   [('name','str'),('Height','u64'),('Width','u64'),('PixelFormat','u64')]),
}
CLIENT={'DrawableLifetime','ClientDrawable','ImageQueueInsert'}
UINT_TYPES={'uint64','uint64-hex-lowercase','uint64-hex-uppercase'}


class AuditError(Exception):
 def __init__(self,code,reason):super().__init__(reason);self.code=code


@dataclass(frozen=True)
class Limits:
 scan_rows:int=32768
 pids:int=128
 objects:int=1024
 candidate_ids:int=64
 target_surfaces:int=64
 contexts:int=512
 formats:int=128
 samples:int=2
 output_bytes:int=8*1024**2
 reserve_bytes:int=512*1024
 def __post_init__(self):
  for key,cap,minimum in [('scan_rows',32768,1),('pids',128,1),('objects',1024,1),('candidate_ids',64,1),
    ('target_surfaces',64,1),('contexts',512,1),('formats',128,1),('samples',4,2),
    ('output_bytes',8*1024**2,4096),('reserve_bytes',512*1024,4096)]:
   value=getattr(self,key)
   if type(value) is not int or not minimum<=value<=cap:raise ValueError('Invalid '+key)
  if self.reserve_bytes>self.output_bytes:raise ValueError('Reserve exceeds total')


def encoded(v):return (json.dumps(v,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')
def digest(v):return hashlib.sha256(v).hexdigest()
def hashes(source):
 result={}
 for name in ('manifest.json','payloads.bin','payloads.jsonl','events.jsonl'):
  h=hashlib.sha256()
  with (source/name).open('rb') as stream:
   for block in iter(lambda:stream.read(65536),b''):h.update(block)
  result[name]=h.hexdigest()
 return result


@contextmanager
def reviewed_reader():
 with READER_PATH.open('rb') as stream:raw=stream.read(256*1024+1)
 if len(raw)>256*1024 or digest(raw)!=READER_SHA:raise AuditError('reader_integrity','Reviewed reader differs')
 name='perfcollectios._ownership_reviewed_reader';previous=sys.modules.get(name)
 module=types.ModuleType(name);module.__file__=str(READER_PATH);sys.modules[name]=module
 try:
  exec(compile(raw,str(READER_PATH),'exec'),module.__dict__);yield module
 finally:
  if previous is None:sys.modules.pop(name,None)
  else:sys.modules[name]=previous


def describe():
 return {'schema':SCHEMA,'mode':'describe','offline_only':True,'sdk_imported':False,'device_operations':False,
  'reader_sha256':READER_SHA,'profile':PROFILE,'limits':vars(Limits()),'app_fps':'not_proven',
  'ownership_verified':False,'actual_presentation_verified':False}


def raw_value(value,depth=0):
 if depth>6:raise AuditError('field_budget','Native value depth exceeded')
 if type(value) is bytes:
  if len(value)>4096:raise AuditError('field_budget','Native byte value oversized')
  return {'type':'bytes','length':len(value),'hex':value.hex()}
 if type(value) is str:
  if len(value)>4096 or len(value.encode('utf-8'))>4096:raise AuditError('field_budget','Native string oversized')
  return {'type':'str','value':value}
 if value is None or type(value) in (int,bool):return {'type':type(value).__name__,'value':value}
 if type(value) in (list,tuple) and len(value)<=32:
  return {'type':type(value).__name__,'items':[raw_value(x,depth+1) for x in value]}
 raise AuditError('native_type','Unsupported native field type')


def fields(symbols,fmt,args):
 spec=SPECS.get(symbols[2])
 if spec is None:return {},'unregistered_symbol'
 if symbols[:2]!=spec[:2] or type(fmt) is not str or digest(fmt.encode('utf-8'))!=spec[2]:return {},'unregistered_format'
 if type(args) is not list or len(args)!=len(spec[3]):return {},'argument_layout'
 result={}
 for (name,kind),arg in zip(spec[3],args):
  if type(arg) is not dict or set(arg)!= {'type','value'}:return {},'argument_layout'
  value=arg['value'];valid=False
  if kind.startswith('u'):
   valid=arg['type'] in UINT_TYPES and type(value) is int and 0<=value<1<<int(kind[1:])
  elif kind=='float':valid=arg['type']=='fixed-decimal' and type(value) is float and math.isfinite(value)
  elif kind=='str':valid=arg['type']=='string' and type(value) is str and len(value.encode('utf-8'))<=1024
  elif kind=='data':
   valid=arg['type']=='data' and type(value) is str and len(value)<=8192 and re.fullmatch(r'(?:[0-9a-fA-F]{2})*',value) is not None
  if not valid:return {},'field_type_or_width'
  result[name]={'sdk_type':arg['type'],'domain':kind,'value':value}
 return result,'exact_profile_fields'


def scope_key(row):
 return (row['pid'],row['path'],row['scope_hex'])


def endpoint(row):
 return {key:row[key] for key in ('row_order','row_in_payload','payload_ref','pid','path','scope_hex','symbols',
  'identifier','raw_time','format_sha256','native_process','native_thread','process_image_path_raw','event_type')}


def replay(source,reader,limits):
 manifest=reader._load_json(source/'manifest.json',1024**2,'manifest')
 prepared=reader._prepare_source(source,manifest,reader.Limits());parser=reader._SDKReplayParser(reader.Limits())
 from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
 order=0
 with (source/'payloads.bin').open('rb') as stream:
  for entry in prepared['index']:
   if entry['kind']!='data':continue
   ref=entry['raw_ref'];stream.seek(ref['offset']);blob=stream.read(ref['length'])
   if len(blob)!=ref['length'] or digest(blob)!=ref['sha256']:raise AuditError('integrity_error','Confirmed DATA range/SHA mismatch')
   if blob.startswith(b'bplist'):continue
   for in_payload,(native_row,native) in enumerate(parser.feed(blob),1):
    if order>=limits.scan_rows:return
    order+=1
    pid=getattr(native_row,'process',None);path=getattr(native_row,'process_image_path',None);raw_path=raw_value(path)
    if type(path) is bytes:
     try:path=path.rstrip(b'\0').decode('utf-8')
     except UnicodeDecodeError:path=None
    if type(path) is not str or len(path.encode('utf-8'))>4096:path=None
    scope=getattr(native_row,'scope',None);identifier=getattr(native_row,'identifier',None)
    if type(scope) is not bytes or len(scope)>64:scope_hex=None
    else:scope_hex=scope.hex()
    if type(identifier) is bytes and len(identifier)<=64:ident={'length':len(identifier),'hex':identifier.hex()}
    else:ident=None
    symbols=tuple(getattr(native_row,k,None) for k in ('subsystem','category','name'))
    fmt=getattr(native_row,'format_string',None)
    if type(fmt) is not str or len(fmt.encode('utf-8'))>8192:fmt=None
    args=decode_message_arguments(getattr(native_row,'message',None)) if symbols[2] in SPECS else None
    named,status=fields(symbols,fmt,args)
    yield {'pid':pid,'path':path,'scope_hex':scope_hex,'identifier':ident,'symbols':symbols,
     'event_type':getattr(native_row,'event_type',None),
     'row_order':order,'row_in_payload':in_payload,'payload_ref':dict(ref),'raw_time':raw_value(getattr(native_row,'time',None)),
     'native_process':raw_value(native.get('process')),'native_thread':raw_value(native.get('thread')),
     'process_image_path_raw':raw_path,
     'identity_complete':type(pid) is int and pid>0 and path is not None and bool(scope_hex) and 'process' in native,
     'format':fmt,'format_sha256':digest(fmt.encode('utf-8')) if fmt is not None else None,'fields':named,'field_status':status}


class Audit:
 def __init__(self,pid,limits):
  self.pid,self.limits=pid,limits;self.target_ids={};self.surfaces=set();self.omitted=Counter();self.counts=Counter()
  self.processes={};self.objects={};self.id_contexts={};self.formats={};self.named_object_keys=Counter()
  self.examples=[];self.graphic_clients=set();self.source_order_last=0
  self.metadata=[];self.frame_examples=[]

 def sample(self,entry,row):
  if len(entry['samples'])<self.limits.samples:entry['samples'].append(endpoint(row))
  entry['last']=endpoint(row)

 def discover(self,row):
  if row['pid']!=self.pid or row['symbols'][0] not in ('com.apple.coreanimation','com.apple.FramePacing'):return
  if row['identifier']:
   key=(row['identifier']['length'],row['identifier']['hex'])
   if key not in self.target_ids:
    if len(self.target_ids)>=self.limits.candidate_ids:self.omitted['candidate_ids']+=1
    else:self.target_ids[key]={'identifier':row['identifier'],'source':endpoint(row)}
  if row['symbols'][2] in CLIENT and row['field_status']=='exact_profile_fields':
   value=row['fields']['surfaceID']['value']
   if len(self.surfaces)<self.limits.target_surfaces or value in self.surfaces:self.surfaces.add(value)
   else:self.omitted['target_surfaces']+=1

 def observe(self,row):
  self.counts['rows']+=1
  if row['row_order']<=self.source_order_last:self.omitted['source_order_anomaly']+=1
  self.source_order_last=row['row_order']
  key=scope_key(row)
  if key not in self.processes:
   if len(self.processes)>=self.limits.pids:self.omitted['pid_path_scopes']+=1
   else:self.processes[key]={'pid':row['pid'],'path':row['path'],'scope_hex':row['scope_hex'],'rows':0,'sample':endpoint(row)}
  if key in self.processes:self.processes[key]['rows']+=1
  relevant=row['symbols'][0] in ('com.apple.coreanimation','com.apple.FramePacing')
  fmt=row['format']
  # Names in format annotations are inventoried only; no free-text number extraction.
  names=re.findall(r'(?:^|[, {])name=([A-Za-z][A-Za-z0-9_]*)',fmt or '')
  object_names=[name for name in names if re.search(r'^(?:.*(?:owner|queue|surface|object|generation|parent|handle|reference).*|(?:client|process)?pid)$',name,re.I)]
  for name in object_names:
   if name in self.named_object_keys or len(self.named_object_keys)<64:self.named_object_keys[name]+=1
   else:self.omitted['field_name_keys']+=1
  if relevant or object_names:
   self.counts['graphics_or_named_object_rows']+=1
   fk=(row['symbols'],row['format_sha256'])
   if fk not in self.formats:
    if len(self.formats)>=self.limits.formats:self.omitted['formats']+=1
    else:self.formats[fk]={'symbols':row['symbols'],'sha256':row['format_sha256'],'text':fmt,
     'status':row['field_status'],'named_object_annotations':object_names,'count':0,'sample':endpoint(row)}
   if fk in self.formats:self.formats[fk]['count']+=1
  if relevant and row['symbols'][2] in SPECS and row['field_status']!='exact_profile_fields':
   self.omitted['unsupported_profile_rows']+=1
  if relevant and row['symbols'][2] in SPECS and row['identifier'] is None:self.omitted['missing_or_oversize_identifier']+=1
  if object_names and row['field_status']!='exact_profile_fields':self.omitted['unparsed_named_object_rows']+=1
  identifier=row['identifier'];ik=(identifier['length'],identifier['hex']) if identifier else None
  if ik in self.target_ids:
   ck=(ik,key,row['symbols'])
   if ck not in self.id_contexts:
    if len(self.id_contexts)>=self.limits.contexts:self.omitted['id_contexts']+=1
    else:self.id_contexts[ck]={'identifier':identifier,'pid':row['pid'],'path':row['path'],'scope_hex':row['scope_hex'],'identity_complete':row['identity_complete'],
      'symbols':row['symbols'],'count':0,'surface_values':[],'samples':[]}
   if ck in self.id_contexts:
    entry=self.id_contexts[ck];entry['count']+=1;self.sample(entry,row)
    if row['symbols'][2] in CLIENT and row['field_status']=='exact_profile_fields':
     value=row['fields']['surfaceID']['value']
     if value not in entry['surface_values']:
      if len(entry['surface_values'])<64:entry['surface_values'].append(value)
      else:self.omitted['id_surface_values']+=1
  if row['field_status']!='exact_profile_fields':return
  self.counts['decoded_'+row['symbols'][2]]+=1
  if not row['identity_complete']:
   self.omitted['missing_graphics_identity']+=1;return
  if row['symbols'][2] in CLIENT:
   if key in self.graphic_clients or len(self.graphic_clients)<self.limits.pids:self.graphic_clients.add(key)
   else:self.omitted['client_emitters']+=1
  if row['symbols'][2]=='FrameUpdate':
   self.counts['empty_contributors' if row['fields']['contributors']['value']=='' else 'nonempty_contributors_unknown']+=1
   if len(self.frame_examples)<self.limits.samples:self.frame_examples.append({'endpoint':endpoint(row),'contributors':row['fields']['contributors']})
  if row['symbols'][2]=='CAMetalLayerMetadata' and row['pid']==self.pid and len(self.metadata)<self.limits.samples:
   self.metadata.append({'endpoint':endpoint(row),'fields':row['fields']})
  for name,field in row['fields'].items():
   if name!='surfaceID' and re.fullmatch(r'sample[0-2]Surface',name) is None:continue
   value=field['value']
   if value not in self.surfaces:continue
   namespace=(row['symbols'][0],row['symbols'][1],row['symbols'][2],name)
   ok=(key,namespace,value,ik)
   if ok not in self.objects:
    if len(self.objects)>=self.limits.objects:self.omitted['object_groups']+=1;continue
    self.objects[ok]={'pid':row['pid'],'path':row['path'],'scope_hex':row['scope_hex'],'namespace':namespace,
     'field':name,'value':value,'identifier':identifier,'count':0,'generations':{},'samples':[],'sample_fields':row['fields'],'event_types':{}}
   entry=self.objects[ok];entry['count']+=1;self.sample(entry,row)
   event_type=row['event_type']
   if event_type in entry['event_types'] or len(entry['event_types'])<8:entry['event_types'][event_type]=entry['event_types'].get(event_type,0)+1
   else:self.omitted['event_type_keys']+=1
   for generation in ('sampleGeneration','queueGeneration'):
    if generation in row['fields']:
     values=entry['generations'].setdefault(generation,[]);g=row['fields'][generation]['value']
     if g not in values:
      if len(values)<64:values.append(g)
      else:self.omitted['generations']+=1

 def matrix(self,scan_complete):
  objects=list(self.objects.values());contexts=list(self.id_contexts.values());matrix=[];candidates=[]
  incomplete=not scan_complete or bool(self.omitted)
  other_clients=[key for key in self.graphic_clients if key[0]!=self.pid]
  for value in sorted(self.surfaces):
   clients=[o for o in objects if o['pid']==self.pid and o['namespace'][2] in CLIENT]
   clients=[o for o in clients if o['value']==value]
   systems=[o for o in objects if o['pid']!=self.pid and o['namespace'][2]=='ImageQueueSample' and o['value']==value]
   collisions=[o for o in objects if o['pid']!=self.pid and o['namespace'][2] in CLIENT and o['value']==value]
   matrix.append({'hypothesis':'value_has_only_target_client_observations','surface_value':value,
    'result':'refuted' if collisions else 'coverage_insufficient' if incomplete or not other_clients else 'unproven_candidate',
    'reason':'other client PID/path observes same number; not proof of different global surfaces' if collisions else
     'no other supported client stream / incomplete coverage' if incomplete or not other_clients else 'no observed collision is not global uniqueness',
    'counterexamples':collisions[:self.limits.samples]})
   for system in systems:
    candidates.append({'surface_value':value,'client_group_count':len(clients),'client_groups':clients[:self.limits.samples],'system_group':system,
     'status':'coverage_insufficient' if not clients else 'unproven_candidate','collision_coverage':'insufficient' if incomplete or not other_clients else 'observed_only_not_global',
     'same_number_only':True,'independent_shared_namespace_verified':False,'lifecycle_verified':False,
     'other_client_collision_groups':len(collisions),'generation_bridge':'sampleGeneration and queueGeneration not equated',
     'actual_presentation_verified':False})
  for ik,target in self.target_ids.items():
   entries=[c for c in contexts if (c['identifier']['length'],c['identifier']['hex'])==ik]
   emitted={(c['pid'],c['path'],c['scope_hex'],tuple(c['symbols'][:2])) for c in entries if c['identity_complete']}
   surface_rows=[o for o in objects if o['identifier']==target['identifier'] and o['namespace'][2] in CLIENT]
   distinct={o['value'] for o in surface_rows}
   distinct_examples=list({o['value']:o for o in surface_rows}.values())[:self.limits.samples]
   matrix.append({'hypothesis':'raw_identifier_selects_single_observed_emitter_namespace','identifier':target['identifier'],
    'result':'refuted' if len(emitted)>1 else 'coverage_insufficient' if incomplete else 'unproven_candidate',
    'observed_contexts':len(emitted),'reason':'raw byte equality is not a namespace/owner bridge',
    'examples':entries[:self.limits.samples]})
   matrix.append({'hypothesis':'raw_queue_identifier_selects_single_surface_or_drawable','identifier':target['identifier'],
    'result':'refuted' if len(distinct)>1 else 'coverage_insufficient' if incomplete or not distinct else 'unproven_candidate',
    'surface_values':sorted(distinct),'reason':'multiple named surfaces share the same full identifier; a queue may legitimately own multiple surfaces',
    'examples':distinct_examples})
  reused=defaultdict(list)
  for o in objects:
   k=(o['pid'],o['path'],o['scope_hex'],tuple(o['namespace']),o['value']);reused[k].append(o)
  for entries in reused.values():
   if len(entries)>1 or any(len(g)>1 for e in entries for g in e['generations'].values()):
    matrix.append({'hypothesis':'surface_alone_selects_one_observed_queue_generation_context',
     'result':'refuted','reason':'different full queue IDs or generation values in the same observed namespace; lifecycle still unknown',
     'examples':entries[:self.limits.samples]})
  matrix.append({'hypothesis':'all_observed_FrameUpdate_contributors_explicitly_list_target_pid','result':'refuted' if self.counts['empty_contributors'] else 'coverage_insufficient',
   'empty_contributors':self.counts['empty_contributors'],'examples':self.frame_examples,
   'reason':'empty data contains no explicit owner list; does not refute all other association routes'})
  queue_ids={tuple(o['identifier'].items()) for o in objects if o['pid']==self.pid and o['namespace'][2] in CLIENT and o['identifier']}
  if queue_ids and self.metadata:
   identical=any(tuple(m['endpoint']['identifier'].items()) in queue_ids for m in self.metadata if m['endpoint']['identifier'])
   matrix.append({'hypothesis':'queue_and_shared_metadata_have_identical_full_identifier_bytes',
    'result':'unproven_candidate' if identical else 'refuted',
    'reason':'exact full byte claim only; different encoding/namespace may still relate, cannot truncate or infer ABI',
    'queue_id_examples':[dict(value) for value in list(queue_ids)[:self.limits.samples]],'metadata_examples':self.metadata})
  return {'candidates':candidates,'matrix':matrix,'object_groups':objects,'raw_identifier_contexts':contexts,
   'target_surface_values':sorted(self.surfaces),'target_identifiers':list(self.target_ids.values()),
   'supported_other_client_emitter_count':len(other_clients),'coverage_complete_for_no_collision_claim':False,
   'independent_connection_fields':{'recognized_shared_namespace_bridge':False,'creation_destruction_bridge':False,
      'observed_generations_only_not_lifecycle':True,'metadata_full_identifier_not_truncated':True},
   'competing_explanations':['same surface number in process-local namespaces','offscreen/reused surface without lifecycle',
      'system cached old object','unknown process/queue generation','legitimately shared surface with multiple clients']}


def analyze(source,target_pid,output,*,limits=None):
 limits=limits or Limits()
 if type(target_pid) is not int or not 0<target_pid<2**31:raise ValueError('Positive target PID required')
 source,output=Path(source).resolve(),Path(output).resolve()
 if output.exists() or source==output or source in output.parents:raise ValueError('Exclusive output outside input required')
 output.mkdir(parents=True,exist_ok=False)
 report={**describe(),'mode':'analyze','analysis_status':'running','target_pid':target_pid,'limits':vars(limits)}
 before=None;audit=Audit(target_pid,limits);model={}
 try:
  before=hashes(source);report['source_hashes_before']=before
  with reviewed_reader() as reader:
   manifest=reader._load_json(source/'manifest.json',1024**2,'manifest');prepared=reader._prepare_source(source,manifest,reader.Limits())
   report['source_status']={'capture_status':manifest.get('capture_status'),'derivation_status':manifest.get('derivation_status'),
    'original_status':manifest.get('status'),'durability':prepared['durability']}
   first=second=0;fingerprints=[hashlib.sha256(),hashlib.sha256()]
   def fingerprint(row):return encoded({k:row[k] for k in ('pid','path','scope_hex','identifier','symbols','row_order','row_in_payload',
      'payload_ref','raw_time','native_process','native_thread','process_image_path_raw','field_status','fields','format_sha256','event_type')})
   for row in replay(source,reader,limits):first+=1;fingerprints[0].update(fingerprint(row));audit.discover(row)
   if not audit.surfaces:audit.omitted['missing_target_surfaces']+=1
   for row in replay(source,reader,limits):second+=1;fingerprints[1].update(fingerprint(row));audit.observe(row)
   if first!=second or fingerprints[0].digest()!=fingerprints[1].digest():raise AuditError('replay_mismatch','Pass row fingerprints differ')
   scan_complete=second<limits.scan_rows
   model=audit.matrix(scan_complete)
   report.update(sdk_imported=True,passes=[first,second],pass_fingerprints=[h.hexdigest() for h in fingerprints],counts=dict(audit.counts),omitted=dict(audit.omitted),
    processes=list(audit.processes.values()),format_registry=list(audit.formats.values()),named_object_annotations=dict(audit.named_object_keys))
   report['analysis_status']='completed' if scan_complete and not audit.omitted else 'coverage_insufficient'
 except Exception as exc:
  report['analysis_status']='error';report['error']={'code':getattr(exc,'code','offline_error'),'type':type(exc).__name__,'message':str(exc)[:256] if isinstance(exc,AuditError) else 'Offline validation stopped'}
 finally:
  try:
   after=hashes(source);report['source_hashes_after']=after;report['source_files_unchanged']=before is not None and before==after
   if before is not None and before!=after:report['analysis_status']='error';report['error']={'code':'source_changed'}
  except OSError:report['source_files_unchanged']=False;report['analysis_status']='error'
 # Details are bounded groups/examples only, not another full ledger.
 detail=encoded(model);detail_budget=limits.output_bytes-limits.reserve_bytes
 if len(detail)>detail_budget:
  detail=encoded({'details_omitted':'output budget','candidate_count':len(model.get('candidates',[]))})
  if len(detail)>detail_budget:detail=b''
  report['analysis_status']='coverage_insufficient' if report['analysis_status']!='error' else 'error'
  report['details_omitted']=True
  model={}
 with (output/'audit.json').open('xb') as stream:stream.write(detail)
 report['detail_file']={'file':'audit.json','bytes':len(detail),'sha256':digest(detail)}
 report['matrix_counts']=dict(Counter(row['result'] for row in model.get('matrix',[])))
 report['candidate_count']=len(model.get('candidates',[]))
 raw=encoded(report)
 if len(raw)>limits.reserve_bytes:
  report={k:report.get(k) for k in ('schema','analysis_status','error','target_pid','passes','counts','omitted','source_status',
   'source_hashes_before','source_hashes_after','source_files_unchanged','detail_file','matrix_counts','candidate_count','app_fps','ownership_verified','actual_presentation_verified')}
  report['summary_only']=True
  if report['analysis_status']=='completed':report['analysis_status']='coverage_insufficient'
  raw=encoded(report)
 if len(raw)>limits.reserve_bytes:raise AuditError('summary_budget','Mandatory summary exceeds reserve')
 with (output/'report.json').open('xb') as stream:stream.write(raw)
 return report
