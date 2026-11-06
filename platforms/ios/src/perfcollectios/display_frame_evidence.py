"""Bounded offline display-field observations. No presentation/App attribution ABI."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import types

SCHEMA = 'perfcollectios-display-frame-evidence-v1'
PROFILE = 'observed-ios26.6.1-23G83-20261030'
READER_PATH = Path(__file__).with_name('activity_frame_evidence.py')
READER_SHA256 = '11f8145cccb4ba707992f7696a035439c7a22ae8c45d0ab0fd0bac46ee6f340e'
FRAME_FORMAT = ('Unique ID is a pack of two 32-bit update_seed and swap_id. '
    'base_mct=%{signpost.generator:base_mct}llu  args1=%{public, name=args1}#llx '
    'args2=%{public, name=args2}#llx contributors=%{public, name=contributors}.*P '
    'FrameLifetimeInterval=%{name=FrameLifetimeInterval,signpost.generator:begin_end_32b}llu  '
    'FrameRender=%{name=FrameRender,signpost.generator:begin_end_32b}llu  '
    'FrameReady=%{name=FrameReady,signpost.generator:event}u  '
    'FramePrevious=%{name=FramePrevious,signpost.generator:event}llu  '
    'FrameProcess=%{name=FrameProcess,signpost.generator:begin_end_32b}llu ')
SAMPLE_FORMAT = ('ID is queue ID. surfaceID=%{public, name=surfaceID}#x '
    'serverSamplingTime=%{public, name=serverSamplingTime}f updateSeed=%{public, name=updateSeed}#x '
    'queueGeneration=%{public, name=queueGeneration}u '
    'samples=[(%{public, name=sample0Surface}#x, %{public, name=sample0State}c), '
    '(%{public, name=sample1Surface}#x, %{public, name=sample1State}c), '
    '(%{public, name=sample2Surface}#x, %{public, name=sample2State}c), ...]')
FRAME_FIELDS = ('base_mct','args1','args2','contributors','FrameLifetimeInterval',
                'FrameRender','FrameReady','FramePrevious','FrameProcess')
SAMPLE_FIELDS = ('surfaceID','serverSamplingTime','updateSeed','queueGeneration',
                 'sample0Surface','sample0State','sample1Surface','sample1State','sample2Surface','sample2State')
SYMBOLS = {'FrameUpdate':('com.apple.coreanimation','IOMFBServer','FrameUpdate'),
           'ImageQueueSample':('com.apple.coreanimation','CAImageQueue','ImageQueueSample')}
MASK32 = (1 << 32)-1


class AnalysisError(Exception):
    def __init__(self, code, reason):
        super().__init__(reason);self.code = code


@dataclass(frozen=True)
class Limits:
    scan_rows: int = 32768
    events: int = 4096
    emitters: int = 64
    samples: int = 16
    output_bytes: int = 8*1024**2
    reserve_bytes: int = 512*1024
    field_bytes: int = 4096

    def __post_init__(self):
        for name,maximum,minimum in (('scan_rows',32768,1),('events',4096,1),('emitters',64,1),
            ('samples',16,1),('output_bytes',8*1024**2,4096),('reserve_bytes',512*1024,4096),('field_bytes',4096,64)):
            value = getattr(self,name)
            if type(value) is not int or not minimum<=value<=maximum:raise ValueError('Invalid bounded '+name)
        if self.reserve_bytes>self.output_bytes:raise ValueError('Report reserve exceeds total')


def describe():
    return {'schema':SCHEMA,'default_mode':'describe','device_operations':False,'sdk_imported':False,
        'profile':PROFILE,'reader_sha256':READER_SHA256,'app_fps':'not_proven',
        'generator_time_conversion':'unsupported_no_verified_generator_ABI','limits':vars(Limits())}


def encoded(value):
    return (json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')


def digest(raw):return hashlib.sha256(raw).hexdigest()


def hashes(source):
    result = {}
    for name in ('manifest.json','payloads.bin','payloads.jsonl','events.jsonl'):
        h = hashlib.sha256()
        with (Path(source)/name).open('rb') as stream:
            for block in iter(lambda:stream.read(65536),b''):h.update(block)
        result[name] = h.hexdigest()
    return result


@contextmanager
def reviewed_reader():
    with READER_PATH.open('rb') as stream:raw = stream.read(256*1024+1)
    if len(raw)>256*1024 or digest(raw)!=READER_SHA256:
        raise AnalysisError('reader_integrity_error','Reviewed reader bytes differ')
    name = 'perfcollectios._display_reviewed_activity_reader'
    previous = sys.modules.get(name);module = types.ModuleType(name);module.__file__ = str(READER_PATH)
    sys.modules[name] = module
    try:
        exec(compile(raw,str(READER_PATH),'exec'),module.__dict__)
        yield module
    finally:
        if previous is None:sys.modules.pop(name,None)
        else:sys.modules[name] = previous


def raw_value(value, maximum=4096, depth=0):
    if depth>8:raise AnalysisError('field_budget','Native field nesting exceeded')
    if value is None or type(value) in (bool,int):return value
    if type(value) is bytes:
        if len(value)>maximum:raise AnalysisError('field_budget','Native bytes exceeded')
        return {'type':'bytes','length':len(value),'hex':value.hex(),'sha256':digest(value)}
    if type(value) is str:
        if len(value.encode('utf-8'))>maximum:raise AnalysisError('field_budget','Native string exceeded')
        return value
    if type(value) in (list,tuple):
        if len(value)>64:raise AnalysisError('field_budget','Native items exceeded')
        return [raw_value(x,maximum,depth+1) for x in value]
    raise AnalysisError('unsupported_native_type','Unreviewed field type')


def u64(value):return type(value) is int and 0<=value<1<<64


def halves(value):
    if not u64(value):raise AnalysisError('integer_width','Expected unsigned 64-bit arithmetic input')
    lo=value&MASK32;hi=value>>32
    return {'lo32':lo,'hi32':hi,'lo_signed_i32_math':lo-(1<<32) if lo>=1<<31 else lo,
            'hi_signed_i32_math':hi-(1<<32) if hi>=1<<31 else hi,
            'zero_halves':[name for name,x in (('lo',lo),('hi',hi)) if x==0],
            'all_one_halves':[name for name,x in (('lo',lo),('hi',hi)) if x==MASK32],
            'meaning':'mathematical_bits_only_no_order_unit_or_sentinel_ABI'}


def identifier_view(value):
    result = {'raw':raw_value(value,64),'packed_u64_status':'unsupported_width_or_type',
              'field_order':'unknown_update_seed_vs_swap_id','namespace_verified':False}
    if type(value) is bytes and len(value)==8:
        result.update(packed_u64_status='eight_byte_little_endian_math_view',
                      little_endian_value=int.from_bytes(value,'little'),halves=halves(int.from_bytes(value,'little')))
    return result


def decode_fields(name, format_string, arguments, profile=PROFILE):
    result = {'status':'unsupported_layout','named':{},'generator_abi_verified':False,
              'derived_times':None,'time_units':'unknown','presentation_verified':False}
    if profile!=PROFILE:result['status']='unsupported_profile';return result
    expected = FRAME_FORMAT if name=='FrameUpdate' else SAMPLE_FORMAT if name=='ImageQueueSample' else None
    if expected is None or format_string!=expected:return result
    names = FRAME_FIELDS if name=='FrameUpdate' else SAMPLE_FIELDS
    if type(arguments) is not list or len(arguments)!=len(names):return result
    for index,(field,arg) in enumerate(zip(names,arguments)):
        if type(arg) is not dict or set(arg)!= {'type','value'}:return result
        kind=arg['type'];value=arg['value']
        if field=='contributors':
            if kind!='data' or type(value) is not str or len(value)>8192 or len(value)%2:return result
            try:bytes.fromhex(value)
            except ValueError:return result
        elif field=='serverSamplingTime':
            import math
            if kind!='fixed-decimal' or type(value) not in (int,float) or not math.isfinite(value):return result
        elif not u64(value) or kind not in ('uint64','uint64-hex-lowercase','uint64-hex-uppercase'):return result
        if field in ('FrameReady','updateSeed','queueGeneration') and type(value) is int and value>MASK32:
            result['status']='format_width_conflict';return result
    result.update(status='exact_observed_format_fields',named={k:dict(v) for k,v in zip(names,arguments)})
    if name=='FrameUpdate':
        result['numeric_math_views']={k:halves(arguments[i]['value']) for i,k in enumerate(names)
            if k in ('args1','args2','FrameLifetimeInterval','FrameRender','FrameProcess')}
        result['generators']={'base_mct':'base_mct','FrameLifetimeInterval':'begin_end_32b',
            'FrameRender':'begin_end_32b','FrameReady':'event','FramePrevious':'event','FrameProcess':'begin_end_32b'}
        result['contributors_interpretation']='raw_data_only_never_App_PID_list'
    return result


def process_identity(row,native,limits):
    value = getattr(row,'process_image_path',None);path=None
    if type(value) is bytes and len(value)<=limits.field_bytes:
        try:path=value.rstrip(b'\0').decode('utf-8')
        except UnicodeDecodeError:pass
    elif type(value) is str and len(value.encode('utf-8'))<=limits.field_bytes:path=value
    return {'process':getattr(row,'process',None),'native_process':raw_value(native.get('process'),limits.field_bytes),
        'native_thread':raw_value(native.get('thread'),limits.field_bytes),
        'native_process_field_present':'process' in native,'process_image_path_raw':raw_value(value,limits.field_bytes),
        'process_image_path_observation':path,'sender_image_path':raw_value(getattr(row,'sender_image_path',None),limits.field_bytes),
        'identity_basis':'row process field plus observed process image path, not numeric PID naming',
        'process_instance':'unknown','pid_reuse':'unknown','App_owner':'unknown'}


def record(row,native,ref,order,in_payload,arguments,profile,limits):
    name=getattr(row,'name',None);fmt=getattr(row,'format_string',None)
    if type(fmt) is not str or len(fmt.encode('utf-8'))>limits.field_bytes:
        fmt_info={'status':'omitted_format_budget','sha256':digest(fmt.encode()) if type(fmt) is str else None}
        fields=decode_fields(name,None,arguments,profile)
    else:
        fmt_info={'status':'observed','sha256':digest(fmt.encode())}
        fields=decode_fields(name,fmt,arguments,profile)
    if len(arguments)>64:raise AnalysisError('field_budget','Argument item budget exceeded')
    # Only selected graphics formats/arguments enter output; unrelated log bodies do not.
    if len(encoded(arguments))>16*1024:raise AnalysisError('field_budget','Argument byte budget exceeded')
    return {'schema':'display-field-row-v1','row_order':order,'row_in_payload':in_payload,'payload_ref':dict(ref),
        'field_byte_offsets':'unknown_whole_payload_reference_only','name':name,
        'symbols':{key:getattr(row,key,None) for key in ('subsystem','category','name','event_type')},
        'identity':process_identity(row,native,limits),'identifier':identifier_view(getattr(row,'identifier',None)),
        'scope':raw_value(getattr(row,'scope',None),64),'raw_time':raw_value(getattr(row,'time',None),64),
        'format':fmt_info,'arguments':arguments,'fields':fields,'profile':profile,
        'profile_scope':'exact_format_observation_on_saved_build_not_cross_version_ABI',
        'business_phase':'unknown','actual_presentation_verified':False,'app_fps':'not_proven'}


def emitter_key(item):
    identity=item['identity'];scope=item['scope']
    return (identity['process'],scope.get('hex') if isinstance(scope,dict) else None,
            digest(encoded(identity['process_image_path_raw'])))


class Relations:
    def __init__(self,limits):self.limits=limits;self.items=[];self.omitted=0
    def add(self,item):
        if len(self.items)>=self.limits.events:self.omitted+=1
        else:self.items.append(item)
    def report(self):
        groups=defaultdict(list);omitted_emitters=0;counts=Counter()
        for item in self.items:
            identity=item['identity'];scope=item['scope']
            if type(identity['process']) is not int or identity['process']<=0 or not identity['native_process_field_present'] or \
                    not isinstance(scope,dict) or not scope.get('hex') or identity['process_image_path_observation'] is None:
                counts['insufficient_emitter_identity_for_relation']+=1;continue
            key=emitter_key(item)
            if key not in groups and len(groups)>=self.limits.emitters:omitted_emitters+=1;continue
            groups[key].append(item)
        samples=[];unmatched=[];identities=[]
        for key,items in groups.items():
            seeds=Counter(x['fields']['named']['updateSeed']['value'] for x in items
                if x['name']=='ImageQueueSample' and x['fields']['status']=='exact_observed_format_fields')
            previous=None;seen=set();last_time=None;seen_ids=set();last_halves=None
            for item in items:
                rawtime=item['raw_time'];value=int.from_bytes(bytes.fromhex(rawtime['hex']),'little') if isinstance(rawtime,dict) and rawtime['length']==8 else None
                if value is not None and last_time is not None and value<last_time:counts['nonmonotonic_native_integer_observations']+=1
                if value is not None:last_time=value
                signature=digest(encoded({k:item[k] for k in ('name','identifier','raw_time','arguments')}))
                if signature in seen:counts['duplicate_record_observations']+=1
                seen.add(signature)
                if item['name']=='ImageQueueSample' and item['fields']['status']=='exact_observed_format_fields':previous=item;continue
                if item['name']!='FrameUpdate':continue
                counts['FrameUpdate_retained']+=1
                view=item['identifier'];named=item['fields']['named']
                if 'halves' not in view or not named:counts['unsupported_FrameUpdate_for_relation']+=1;continue
                ident=view['raw']['hex']
                if ident in seen_ids:counts['reused_FrameUpdate_identifier_observations']+=1
                seen_ids.add(ident)
                if last_halves is not None:
                    for half in ('lo32','hi32'):
                        delta=(view['halves'][half]-last_halves[half])&MASK32
                        counts[half+'_successive_plus_one' if delta==1 else half+'_successive_other']+=1
                        if view['halves'][half]<last_halves[half]:counts[half+'_decreased_raw_value']+=1
                last_halves=view['halves']
                if named['contributors']['value']=='':counts['empty_contributors']+=1
                else:counts['nonempty_contributors_not_interpreted']+=1
                for half in ('lo32','hi32'):
                    equal=view['halves'][half] in seeds
                    counts[half+'_has_equal_seed_anywhere_same_emitter']+=int(equal)
                    if not equal and len(unmatched)<self.limits.samples:
                        unmatched.append({'FrameUpdate':self.endpoint(item),'half':half,'value':view['halves'][half],
                            'reason':'no_equal_seed_in_retained_same_emitter_samples; boundary/loss not inferred'})
                if previous is None:
                    counts['no_preceding_sample']+=1
                    if len(unmatched)<self.limits.samples:unmatched.append({'FrameUpdate':self.endpoint(item),'reason':'no_preceding_same_emitter_sample'})
                    continue
                seed=previous['fields']['named']['updateSeed']['value']
                deltas={half:(view['halves'][half]-seed)&MASK32 for half in ('lo32','hi32')}
                for half,delta in deltas.items():
                    label='equal' if delta==0 else 'plus_one_mod32' if delta==1 else 'minus_one_mod32' if delta==MASK32 else 'other'
                    counts[half+'_preceding_sample_'+label]+=1
                positive=any(d in (0,1,MASK32) for d in deltas.values())
                pair={'FrameUpdate':self.endpoint(item),'preceding_ImageQueueSample':self.endpoint(previous),
                    'sample_updateSeed':seed,'modular_deltas':deltas,'field_order_certified':False,
                    'selection':'previous original row from same observed PID/scope/image path; not object binding',
                    'time_units':'unknown','presentation_verified':False}
                dest=samples if positive else unmatched
                if len(dest)<self.limits.samples:dest.append(pair)
            identities.append({'process':key[0],'scope_hex':key[1],
                'process_image_path_observation':items[0]['identity']['process_image_path_observation'],
                'native_process_example':items[0]['identity']['native_process'],'rows':len(items),
                'endpoint':self.endpoint(items[0]),'stable_process_instance_verified':False})
        return {'counts':dict(counts),'numeric_relation_examples':samples,'negative_or_missing_examples':unmatched,
            'emitters':identities,'retained_events':len(self.items),'omitted_events':self.omitted,
            'omitted_emitter_rows':omitted_emitters,'relation_scope':'retained_observations_only',
            'association_verified':False,'frame_id_half_order':'unknown','App_binding_verified':False}
    @staticmethod
    def endpoint(item):
        return {k:item[k] for k in ('row_order','row_in_payload','payload_ref','name')}


class Writer:
    def __init__(self,output,limits):
        self.path=output/'events.jsonl';self.stream=self.path.open('xb');self.limits=limits
        self.bytes=0;self.rows=0;self.omitted=0;self.h=hashlib.sha256()
    def append(self,item):
        raw=encoded(item)
        if self.rows>=self.limits.events or self.bytes+len(raw)>self.limits.output_bytes-self.limits.reserve_bytes:
            self.omitted+=1;return
        self.stream.write(raw);self.bytes+=len(raw);self.rows+=1;self.h.update(raw)
    def close(self):
        self.stream.flush();self.stream.close()


def finish_report(report,remaining):
    raw=encoded(report)
    if len(raw)<=remaining:return raw
    compact={key:report.get(key) for key in ('schema','analysis_status','error','offline_only','device_operations',
        'profile','reader_sha256','counts','passes','source_capture_status','original_derivation_status',
        'source_files_unchanged','source_hashes_before','source_hashes_after','ledger','app_fps','actual_presentation_verified')}
    compact['summary_omitted']='Output budget: formats, identities, relation detail and samples omitted; no semantic upgrade'
    compact['analysis_status']='partial_output_budget' if compact['analysis_status']=='completed' else compact['analysis_status']
    raw=encoded(compact)
    if len(raw)>remaining:raise AnalysisError('summary_budget','Minimum reserved summary exceeded')
    return raw


def analyze(source,output,*,profile=PROFILE,limits=None):
    limits=limits or Limits();source=Path(source).resolve();output=Path(output).resolve()
    if type(profile) is not str or len(profile)>128:raise ValueError('Bounded profile name required')
    if output.exists() or output==source or source in output.parents:
        raise ValueError('Exclusive output outside source required')
    output.mkdir(parents=True,exist_ok=False);writer=Writer(output,limits)
    report={'schema':SCHEMA,'analysis_status':'running','offline_only':True,'device_operations':False,
        'profile':profile,'reader_sha256':READER_SHA256,'counts':{},'passes':[],
        'actual_presentation_verified':False,'app_fps':'not_proven',
        'missing_evidence':['Version-applicable generator bit order/sentinel/relative unit and clock contract',
            'A defined actual displayed stage rather than ready/render labels',
            'Reviewed App instance/object/queue binding (independent Kimi domain)',
            'Complete lifecycle/loss information; source may have unobserved remote loss']}
    before=None;relations=Relations(limits);formats={};metadata=[];signatures={};counts=Counter()
    try:
        before=hashes(source);report['source_hashes_before']=before
        with reviewed_reader() as reader:
            native_limits=reader.Limits()
            manifest=reader._load_json(source/'manifest.json',1024**2,'manifest')
            prepared=reader._prepare_source(source,manifest,native_limits)
            report.update(source_capture_status=manifest.get('capture_status',manifest.get('status')),
                original_derivation_status=manifest.get('derivation_status','unknown'),durability=prepared['durability'],
                input_prefixes=prepared['prefixes'],time_mappings=manifest.get('time_mappings',[]),
                original_capture_errors={'status':manifest.get('status'),'error':manifest.get('error'),
                                         'pipeline_errors':manifest.get('pipeline_errors',[])})
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
            for number in (1,2):
                parser=reader._SDKReplayParser(native_limits);order=0;partial=False;checked=0
                with (source/'payloads.bin').open('rb') as raw:
                    for entry in prepared['index']:
                        if entry['kind']!='data':continue
                        ref=entry['raw_ref'];raw.seek(ref['offset']);blob=raw.read(ref['length'])
                        if len(blob)!=ref['length'] or digest(blob)!=ref['sha256']:
                            raise AnalysisError('integrity_error','Confirmed DATA reference mismatch')
                        if blob.startswith(b'bplist'):continue
                        in_payload=0
                        for row,native in parser.feed(blob):
                            if order>=limits.scan_rows:partial=True;break
                            order+=1;in_payload+=1
                            name=getattr(row,'name',None)
                            triple=tuple(getattr(row,k,None) for k in ('subsystem','category','name'))
                            if name=='CAMetalLayerMetadata' and number==1:
                                counts['metadata_identifier_observed']+=1
                                if len(metadata)<limits.samples:
                                    metadata.append({'row_order':order,'payload_ref':dict(ref),'identifier':identifier_view(getattr(row,'identifier',None)),
                                                     'scope':'width observation only; App object links out of scope'})
                                else:counts['metadata_identifier_examples_omitted']+=1
                            if name not in SYMBOLS or triple!=SYMBOLS[name]:continue
                            args=decode_message_arguments(getattr(row,'message',None))
                            item=record(row,native,ref,order,in_payload,args,profile,limits)
                            if number==1:
                                counts[name]+=1;counts['field_status_'+item['fields']['status']]+=1
                                counts['identifier_width_'+str(item['identifier']['raw']['length'] if isinstance(item['identifier']['raw'],dict) else 'missing')]+=1
                                fmt=getattr(row,'format_string',None)
                                if type(fmt) is str and len(fmt.encode())<=limits.field_bytes and len(formats)<8:
                                    formats[item['format']['sha256']]={'text':fmt,'scope':'observed build only, no generator ABI certification'}
                                elif item['format']['sha256'] not in formats:counts['format_text_observations_omitted']+=1
                                if len(relations.items)<limits.events:signatures[order]=digest(encoded(item))
                                relations.add(item);writer.append(item)
                            elif order in signatures:
                                if digest(encoded(item))!=signatures[order]:raise AnalysisError('row_replay_mismatch','Second pass row differs')
                                checked+=1
                        if partial:break
                report['passes'].append({'pass':number,'decoded_rows':order,'partial_scan':partial,'checked_selected_rows':checked,
                    'carry_bytes_at_end':len(parser.tap._carry),'carry_sha256':digest(parser.tap._carry),
                    'parser_provider':None})
            if report['passes'][1]['checked_selected_rows']!=len(signatures):
                raise AnalysisError('row_replay_mismatch','Selected rows missing from second pass')
            report['relations']=relations.report();report['formats']=formats;report['identifier_width_samples']=metadata
            report['analysis_status']='partial_scan_budget' if any(p['partial_scan'] for p in report['passes']) else (
                'partial_output_budget' if writer.omitted or relations.omitted else
                'partial_unsupported_layout' if any(k.startswith('field_status_') and k!='field_status_exact_observed_format_fields' for k in counts) else 'completed')
    except Exception as exc:
        report['analysis_status']='error'
        report['error']={'code':getattr(exc,'code','offline_error'),'exception_type':type(exc).__name__,
                         'message':str(exc)[:256] if isinstance(exc,AnalysisError) else 'Offline validation/parse stopped'}
    finally:
        writer.close()
        try:
            after=hashes(source);report['source_hashes_after']=after;report['source_files_unchanged']=before is not None and before==after
            if before is not None and before!=after:
                report['analysis_status']='error';report['error']={'code':'integrity_error','message':'Source changed during analysis'}
        except OSError:report['source_files_unchanged']=False;report['analysis_status']='error'
    report['counts']=dict(counts)
    report['ledger']={'file':'events.jsonl','rows':writer.rows,'bytes':writer.bytes,'sha256':writer.h.hexdigest(),
                       'omitted_events':writer.omitted,'output_limit':limits.output_bytes}
    raw=finish_report(report,limits.output_bytes-writer.bytes)
    with (output/'report.json').open('xb') as stream:stream.write(raw)
    return json.loads(raw)
