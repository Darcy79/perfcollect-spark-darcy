"""Finite offline time constraints from confirmed DATA, never a presentation ABI."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
import types

SCHEMA='perfcollectios-frame-time-models-v1'
DISPLAY_PATH=Path(__file__).with_name('display_frame_evidence.py')
DISPLAY_SHA256='293dea9a1383a717bbfb4ac14be1229f41c77c298f6768f9b6cedf37603d9abf'
LAYOUTS=('lo_start_hi_end','hi_start_lo_end','lo_start_hi_duration','hi_start_lo_duration')
MASK32=(1<<32)-1
SECONDARY=(
    'FrameReady_equals_args1_hi','FrameReady_equals_args2_lo','FrameReady_equals_FrameProcess_lo',
    'FrameRender_lo_equals_FrameProcess_hi','native_tick_equals_base_plus_args1_hi',
    'native_tick_equals_base_plus_args2_lo','next_previous_delta_equals_args2_lo',
    'FrameReady_equals_FrameProcess_hi_plus_lo')


class ModelError(Exception):
    def __init__(self,code,reason):super().__init__(reason);self.code=code


@dataclass(frozen=True)
class Limits:
    scan_rows:int=32768
    records:int=4096
    groups:int=64
    samples:int=16
    output_bytes:int=8*1024**2
    reserve_bytes:int=512*1024
    def __post_init__(self):
        for name,maximum,minimum in (('scan_rows',32768,1),('records',4096,1),('groups',64,1),
            ('samples',16,1),('output_bytes',8*1024**2,4096),('reserve_bytes',512*1024,4096)):
            value=getattr(self,name)
            if type(value) is not int or not minimum<=value<=maximum:raise ValueError('Invalid bounded '+name)
        if self.reserve_bytes>self.output_bytes:raise ValueError('Invalid report reserve')


@dataclass(frozen=True)
class Timebase:
    numerator:int
    denominator:int
    def __post_init__(self):
        if any(type(x) is not int or not 0<x<=MASK32 for x in (self.numerator,self.denominator)):
            raise ValueError('Positive uint32 timebase required')
    def ticks_to_seconds(self,value):return Fraction(value)*self.numerator/(self.denominator*10**9)
    def seconds_to_ticks(self,value):return Fraction(value)*self.denominator*10**9/self.numerator
    def json(self):return {'numerator':self.numerator,'denominator':self.denominator,'scope':'observed_mapping_not_generator_ABI'}


def encode(value):return (json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')
def sha(raw):return hashlib.sha256(raw).hexdigest()
def rational(value):
    value=Fraction(value)
    return {'numerator':value.numerator,'denominator':value.denominator,'decimal_approximation':float(value)}


def float_rational(value):
    if type(value) not in (float,int) or not math.isfinite(value):raise ModelError('float_value','Finite numeric sample required')
    return Fraction(value)  # exact float64 binary value; no decimal-string rounding


def split(value,signed=False):
    if type(value) is not int or not 0<=value<1<<64:raise ValueError('uint64 required')
    low=value&MASK32;high=value>>32
    if signed:return tuple(x-(1<<32) if x>=1<<31 else x for x in (low,high))
    return low,high


def interval(value,layout,signed,unit,timebase):
    if layout not in LAYOUTS or unit not in ('device_ticks','nanoseconds'):raise ValueError('Unknown finite model')
    lo,hi=split(value,signed)
    if layout=='lo_start_hi_end':start,end=lo,hi
    elif layout=='hi_start_lo_end':start,end=hi,lo
    elif layout=='lo_start_hi_duration':start,end=lo,lo+hi
    else:start,end=hi,hi+lo
    if unit=='nanoseconds':
        if timebase is None:return None
        factor=Fraction(timebase.denominator,timebase.numerator)
    else:factor=Fraction(1)
    return start*factor,end*factor


@contextmanager
def field_decoder():
    with DISPLAY_PATH.open('rb') as stream:raw=stream.read(128*1024+1)
    if len(raw)>128*1024 or sha(raw)!=DISPLAY_SHA256:raise ModelError('decoder_integrity','Reviewed display decoder differs')
    name='perfcollectios._time_models_reviewed_display';previous=sys.modules.get(name)
    module=types.ModuleType(name);module.__file__=str(DISPLAY_PATH);sys.modules[name]=module
    try:
        exec(compile(raw,str(DISPLAY_PATH),'exec'),module.__dict__);yield module
    finally:
        if previous is None:sys.modules.pop(name,None)
        else:sys.modules[name]=previous


def describe():
    return {'schema':SCHEMA,'mode':'describe','offline_only':True,'sdk_imported':False,'device_operations':False,
        'display_decoder_sha256':DISPLAY_SHA256,'limits':vars(Limits()),'automatic_winner':None,
        'generator_ABI_verified':False,'actual_presentation_verified':False,'app_fps':'not_proven'}


def endpoint(item):
    return {k:item[k] for k in ('row_order','row_in_payload','payload_ref','emitter','raw_time')}


def scope_key(item):
    emitter=item['emitter'];base=item['timebase']
    return (emitter['pid'],emitter['path'],emitter['scope_hex'],None if base is None else (base['numerator'],base['denominator']))


def one_scope(items):
    if len({scope_key(item) for item in items})>1:
        raise ModelError('mixed_scope','Numeric constraints must not cross observed emitter/mapping scopes')


def pair_constraints(frames,limit=16):
    one_scope(frames)
    counts=Counter();details=[];indices=defaultdict(list)
    for i,row in enumerate(frames):indices[row['fields']['FramePrevious']].append(i)
    last=None
    for i,row in enumerate(frames):
        low,high=split(row['fields']['FrameLifetimeInterval']);end=row['fields']['base_mct']+low
        hits=indices.get(end,[]);counts['frames']+=1;counts['zero_high_halves']+=high==0
        if len(hits)==1:
            counts['unique_equal_FramePrevious']+=1
            delta=hits[0]-i;counts['unique_index_delta_'+(str(delta) if abs(delta)<=1 else 'other')]+=1
        elif len(hits)>1:counts['ambiguous_equal_FramePrevious']+=1
        else:counts['no_equal_FramePrevious_in_confirmed_group']+=1
        next_row=frames[i+1] if i+1<len(frames) else None
        if next_row is None:counts['right_boundary_no_next']+=1
        else:
            counts['adjacent_comparisons']+=1
            counts['adjacent_exact_matches']+=end==next_row['fields']['FramePrevious']
            counts['adjacent_mismatches']+=end!=next_row['fields']['FramePrevious']
        if last is not None:
            if row['row_order']<=last['row_order']:counts['nonincreasing_source_row_order']+=1
            if row['fields']['base_mct']<last['fields']['base_mct']:counts['decreased_base_integer']+=1
            if row['native_tick'] is not None and last['native_tick'] is not None and row['native_tick']<last['native_tick']:
                counts['decreased_native_log_integer']+=1
        last=row
        details.append({'kind':'lifetime_next_previous_constraint','current':endpoint(row),
            'base_mct':row['fields']['base_mct'],'FrameLifetimeInterval_raw':row['fields']['FrameLifetimeInterval'],
            'lo32':low,'hi32':high,'predicted_integer':end,'next':endpoint(next_row) if next_row else None,
            'next_FramePrevious':next_row['fields']['FramePrevious'] if next_row else None,
            'exact_equal':end==next_row['fields']['FramePrevious'] if next_row else None,
            'all_equal_indices':hits[:limit],'additional_equal_indices_omitted':max(0,len(hits)-limit),
            'meaning':'integer constraint only; FramePrevious is not certified screen presentation'})
    return dict(counts),details


def model_table(frames,timebase):
    one_scope(frames)
    if not frames:return {'models':[],'identical_start_end_predictions':[],'identical_end_only_predictions':[],
                          'selected_model':None,'reason':'no_frame_observations'}
    models=[];equivalent=defaultdict(list);same_end=defaultdict(list)
    for layout in LAYOUTS:
        for signed in (False,True):
            for unit in ('device_ticks','nanoseconds'):
                key=layout+('/signed' if signed else '/unsigned')+'/'+unit
                pairs=[interval(row['fields']['FrameLifetimeInterval'],layout,signed,unit,timebase) for row in frames]
                if any(p is None for p in pairs):
                    models.append({'model':key,'status':'unknown_timebase_not_evaluated'});continue
                counts=Counter();full=[];ends=[]
                for i,(row,(start,end)) in enumerate(zip(frames,pairs)):
                    counts['observations']+=1;counts['ordered_if_offsets_are_endpoints']+=end>=start
                    counts['zero_length_math']+=end==start;counts['negative_start_math']+=start<0
                    if i+1<len(frames):
                        counts['adjacent_comparisons']+=1
                        counts['exact_next_previous']+=row['fields']['base_mct']+end==frames[i+1]['fields']['FramePrevious']
                    full.append([str(start),str(end)]);ends.append(str(end))
                equivalent[sha(encode(full))].append(key);same_end[sha(encode(ends))].append(key)
                models.append({'model':key,'status':'conditional_math_only','counts':dict(counts),
                    'assumptions':'base and FramePrevious share integer clock; ns conversion uses observed native timebase',
                    'example_offsets_ticks':{'start':rational(pairs[0][0]),'end':rational(pairs[0][1])} if pairs else None})
    return {'models':models,'identical_start_end_predictions':[v for v in equivalent.values()],
        'identical_end_only_predictions':[v for v in same_end.values()],'selected_model':None,
        'signed_sentinel_or_stage_definition_verified':False}


def secondary_checks(frames,limit=16):
    one_scope(frames)
    counts={key:{'comparisons':0,'exact_matches':0} for key in SECONDARY};picked={};period_errors=[]
    for index,row in enumerate(frames):
        f=row['fields'];a1lo,a1hi=split(f['args1']);a2lo,a2hi=split(f['args2'])
        renderlo,renderhi=split(f['FrameRender']);proclo,prochi=split(f['FrameProcess'])
        values=[(f['FrameReady'],a1hi),(f['FrameReady'],a2lo),(f['FrameReady'],proclo),
            (renderlo,prochi),(row['native_tick'],f['base_mct']+a1hi),
            (row['native_tick'],f['base_mct']+a2lo),
            (frames[index+1]['fields']['FramePrevious']-f['FramePrevious'],a2lo) if index+1<len(frames) else (None,None),
            (f['FrameReady'],prochi+proclo)]
        for key,(left,right) in zip(SECONDARY,values):
            if left is None or right is None:continue
            counts[key]['comparisons']+=1;counts[key]['exact_matches']+=left==right
            picked.setdefault((key,left==right),{'hypothesis':key,'current':endpoint(row),'left':left,'right':right,'exact_equal':left==right})
        if index+1<len(frames):period_errors.append(values[6][0]-a2lo)
    examples=[picked[(key,matched)] for key in SECONDARY for matched in (True,False) if (key,matched) in picked][:limit]
    return {'predeclared_constant_free_equalities':counts,'examples':examples,
        'next_previous_delta_minus_args2_lo_integer_range':{'min':min(period_errors),'max':max(period_errors)} if period_errors else None,
        'no_fitted_offset_or_tolerance':True,'interpretation':'exploratory same capture, not stage semantics'}


def clock_witness(frames,samples,timebase):
    one_scope(frames+samples)
    if any(rows[i]['row_order']<=rows[i-1]['row_order'] for rows in (frames,samples) for i in range(1,len(rows))):
        return {'status':'nonincreasing_original_order_no_clock_comparison','clock_equivalence_verified':False}
    previous=None;pairs=[]
    for row in sorted(frames+samples,key=lambda r:r['row_order']):
        if row['kind']=='ImageQueueSample':previous=row
        elif previous is not None:pairs.append((row,previous))
    if timebase is None or not pairs:return {'status':'unknown_timebase_or_no_pairs','clock_equivalence_verified':False}
    def compare(sequence,base):
        first_frame,first_sample=sequence[0]
        p0=first_frame['fields']['FramePrevious'];s0=float_rational(first_sample['fields']['serverSamplingTime'])
        s0tick=base.seconds_to_ticks(s0);residual=[];rounded_matches=0;examples=[]
        for i,(frame,sample) in enumerate(sequence):
            st=base.seconds_to_ticks(float_rational(sample['fields']['serverSamplingTime']))
            delta=frame['fields']['FramePrevious']-p0
            residual.append(Fraction(delta)-(st-s0tick))
            if i:
                match=delta==round(st)-round(s0tick);rounded_matches+=match
                if len(examples)<2:examples.append({'frame':endpoint(frame),'sample':endpoint(sample),
                    'FramePrevious_delta':delta,'sampling_delta_ticks_exact':rational(st-s0tick),
                    'rounded_delta_equal':match,'residual_ticks':rational(residual[-1])})
        return {'pairs':len(sequence),'non_origin_comparisons':max(0,len(sequence)-1),
            'rounded_tick_delta_exact_matches_excluding_origin':rounded_matches,
            'unrounded_delta_residual_ticks':{'min':rational(min(residual)),'max':rational(max(residual))},
            'origin':{'frame':endpoint(first_frame),'sample':endpoint(first_sample)},
            'non_origin_examples':examples,
            'scope':'one fixed origin, no optimized constant; decoded float64 exact binary rational'}
    normal=compare(pairs,timebase)
    forward=[(pairs[i][0],pairs[i+1][1]) for i in range(len(pairs)-1)]
    reverse=[(pairs[i][0],pairs[len(pairs)-1-i][1]) for i in range(len(pairs))]
    sample0=pairs[0][1];s0=float_rational(sample0['fields']['serverSamplingTime']);t0=sample0['native_tick']
    log_residual=[]
    if t0 is not None:
        for _,sample in pairs:
            if sample['native_tick'] is not None:
                log_residual.append(float_rational(sample['fields']['serverSamplingTime'])-s0-
                                    timebase.ticks_to_seconds(sample['native_tick']-t0))
    return {'status':'conditional_clock_delta_observation','main':normal,
        'negative_controls':{'assume_nanosecond_native_unit':compare(pairs,Timebase(1,1)),
            'shift_sample_forward_one':compare(forward,timebase) if forward else None,
            'reverse_sample_order':compare(reverse,timebase)},
        'sample_vs_native_log_delta_residual_seconds':{'min':rational(min(log_residual)),'max':rational(max(log_residual))} if log_residual else None,
        'unmatched_frames_without_preceding_sample':len(frames)-len(pairs),
        'clock_equivalence_verified':False,'actual_presentation_verified':False,
        'selection':'previous original-row sample in same observed PID/path/scope/mapping, not object matching',
        'validation_scope':'same captured data, not an independent device or held-out experiment'}


def load_raw(source,limits,display):
    items=[];counts=Counter();mapping=None;mapping_ref=None
    with display.reviewed_reader() as reader:
        native_limits=reader.Limits();manifest=reader._load_json(source/'manifest.json',1024**2,'manifest')
        prepared=reader._prepare_source(source,manifest,native_limits);parser=reader._SDKReplayParser(native_limits)
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
        partial=False
        with (source/'payloads.bin').open('rb') as binary:
            for entry in prepared['index']:
                if entry['kind']=='plist':
                    value=entry.get('time_mapping')
                    if value is not None:
                        try:mapping=Timebase(value['numerator'],value['denominator']);mapping_ref=entry['seq']
                        except (KeyError,TypeError,ValueError):mapping=None;mapping_ref=None;counts['invalid_time_mapping']+=1
                    continue
                ref=entry['raw_ref'];binary.seek(ref['offset']);blob=binary.read(ref['length'])
                if len(blob)!=ref['length'] or sha(blob)!=ref['sha256']:raise ModelError('integrity_error','Confirmed DATA digest mismatch')
                if blob.startswith(b'bplist'):counts['raw_bplist_not_used_as_guessed_mapping']+=1;continue
                in_payload=0
                for row,native in parser.feed(blob):
                    if counts['decoded_rows']>=limits.scan_rows:partial=True;break
                    counts['decoded_rows']+=1;in_payload+=1
                    name=getattr(row,'name',None)
                    if name not in display.SYMBOLS or tuple(getattr(row,k,None) for k in ('subsystem','category','name'))!=display.SYMBOLS[name]:continue
                    counts[name]+=1
                    fields=display.decode_fields(name,getattr(row,'format_string',None),decode_message_arguments(getattr(row,'message',None)))
                    if fields['status']!='exact_observed_format_fields':counts['unsupported_format']+=1;continue
                    ident=display.process_identity(row,native,display.Limits());scope=getattr(row,'scope',None)
                    if type(ident['process']) is not int or ident['process']<=0 or not ident['native_process_field_present'] or \
                            ident['process_image_path_observation'] is None or type(scope) is not bytes:
                        counts['missing_identity']+=1;continue
                    if len(items)>=limits.records:counts['omitted_retained_records']+=1;continue
                    rawtime=getattr(row,'time',None)
                    item={'kind':name,'row_order':counts['decoded_rows'],'row_in_payload':in_payload,'payload_ref':dict(ref),
                        'emitter':{'pid':ident['process'],'path':ident['process_image_path_observation'],'scope_hex':scope.hex(),
                                   'process_instance':'unknown'},
                        'raw_time':display.raw_value(rawtime,64),'raw_identifier':display.raw_value(getattr(row,'identifier',None),64),
                        'native_tick':int.from_bytes(rawtime,'little') if type(rawtime) is bytes and len(rawtime)==8 else None,
                        'fields':{k:v['value'] for k,v in fields['named'].items()},
                        'timebase':mapping.json() if mapping else None,'timebase_index_seq':mapping_ref,
                        'generator_ABI_verified':False,'actual_presentation_verified':False,'app_fps':'not_proven'}
                    if name=='ImageQueueSample':
                        value=item['fields']['serverSamplingTime'];fraction=float_rational(value)
                        item['sample_float64']={'little_endian_hex':struct.pack('<d',float(value)).hex(),
                            'exact_rational':rational(fraction),'unit_hypothesis':'seconds_not_calibrated'}
                    items.append(item)
                if partial:break
        return items,dict(counts),{'partial_scan':partial,'carry_bytes':len(parser.tap._carry),'parser_provider':None,
            'capture_status':manifest.get('capture_status',manifest.get('status')),'original_status':manifest.get('status'),
            'original_derivation_status':manifest.get('derivation_status','unknown'),'original_error':manifest.get('error'),
            'durability':prepared['durability'],'input_prefixes':prepared['prefixes']}


def finish(report,remaining):
    raw=encode(report)
    if len(raw)<=remaining:return raw
    compact={k:report.get(k) for k in ('schema','analysis_status','error','offline_only','device_operations','counts',
        'source_hashes_before','source_hashes_after','source_files_unchanged','source_status','ledger',
        'generator_ABI_verified','actual_presentation_verified','app_fps')}
    compact['summary_omitted']='Output quota; model tables and finite examples omitted, no model selected'
    if compact['analysis_status']=='completed':compact['analysis_status']='partial_output_budget'
    raw=encode(compact)
    if len(raw)>remaining:raise ModelError('summary_budget','Minimum summary exceeds reserved bytes')
    return raw


def analyze(source,output,*,limits=None):
    limits=limits or Limits();source=Path(source).resolve();output=Path(output).resolve()
    if output.exists() or output==source or source in output.parents:raise ValueError('Exclusive output outside evidence required')
    output.mkdir(parents=True,exist_ok=False)
    ledger_path=output/'evidence.jsonl'
    with ledger_path.open('xb'):pass
    report=describe();report.update(mode='analyze',analysis_status='running',counts={},limits=vars(limits))
    before=None;written=0;rows=0;omitted=0;h=hashlib.sha256()
    try:
        with field_decoder() as display:
            before=display.hashes(source);report['source_hashes_before']=before
            report['sdk_imported']='unknown_until_raw_reader_returns'
            items,counts,status=load_raw(source,limits,display);report['sdk_imported']=True;report['counts']=counts;report['source_status']=status
            groups=defaultdict(list)
            for item in items:
                key=scope_key(item)
                if key not in groups and len(groups)>=limits.groups:
                    report['counts']['omitted_group_records']=report['counts'].get('omitted_group_records',0)+1;continue
                groups[key].append(item)
            details=list(items);models=[]
            for key,values in groups.items():
                frames=[v for v in values if v['kind']=='FrameUpdate'];samples=[v for v in values if v['kind']=='ImageQueueSample']
                base=Timebase(*key[3]) if key[3] is not None else None
                constraints,pairs=pair_constraints(frames,limits.samples);details.extend(pairs)
                models.append({'emitter_scope':[key[0],key[1],key[2]],'timebase':base.json() if base else None,
                    'frames':len(frames),'samples':len(samples),'integer_constraint':constraints,
                    'time_models':model_table(frames,base),'secondary_predicates':secondary_checks(frames,limits.samples),
                    'clock_witness':clock_witness(frames,samples,base)})
            with ledger_path.open('ab') as stream:
                for item in details:
                    raw=encode(item)
                    if rows>=limits.records or written+len(raw)>limits.output_bytes-limits.reserve_bytes:omitted+=1;continue
                    stream.write(raw);h.update(raw);written+=len(raw);rows+=1
            report['groups']=models
            report['analysis_status']='partial_scan_budget' if status['partial_scan'] else (
                'partial_output_budget' if omitted or counts.get('omitted_retained_records') or counts.get('omitted_group_records') else
                'partial_unsupported' if counts.get('unsupported_format') or counts.get('missing_identity') else 'completed')
            after=display.hashes(source);report['source_hashes_after']=after;report['source_files_unchanged']=before==after
            if before!=after:raise ModelError('integrity_error','Input changed during raw replay')
    except Exception as exc:
        report['analysis_status']='error';report['error']={'code':getattr(exc,'code','offline_error'),
            'exception_type':type(exc).__name__,'message':str(exc)[:256] if isinstance(exc,ModelError) else 'Offline raw validation stopped'}
        if before is not None:
            try:
                with field_decoder() as display:report['source_hashes_after']=display.hashes(source)
                report['source_files_unchanged']=before==report['source_hashes_after']
                if not report['source_files_unchanged']:report['error']={'code':'integrity_error','message':'Input changed'}
            except Exception:report['source_files_unchanged']=False
    report['ledger']={'file':'evidence.jsonl','rows':rows,'bytes':written,'sha256':h.hexdigest(),'omitted_records':omitted}
    raw=finish(report,limits.output_bytes-written)
    with (output/'report.json').open('xb') as stream:stream.write(raw)
    return json.loads(raw)
