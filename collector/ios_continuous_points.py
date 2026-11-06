"""Bounded multi-source admission, independent of the device and storage engine.

Reference shape is checked here; physical bytes/seals need separate archive
verification. A successful admission means the persistence callback confirmed
durability, never that a browser has rendered the point.
"""
from copy import deepcopy
import json
import math
import re
from ios_continuous_contract import SOURCES, SAFE_INTEGER, validate_request

COMMON_FILES = {'payloads.jsonl','projections.jsonl','target-liveness.jsonl',
                'source-status.jsonl','receive-journal.jsonl','raw-seal.json','derived-seal.json'}
FILES = {
    'app_frames': COMMON_FILES | {'payloads.bin','selected-events.jsonl','frame-windows.jsonl'},
    'sysmon': COMMON_FILES | {'native-packets.jsonl','process-observations.jsonl'},
    'network': COMMON_FILES | {'native-packets.jsonl','network-observations.jsonl'},
    'graphics': COMMON_FILES | {'native-packets.jsonl','graphics-observations.jsonl'}}
MEMORY = {'memory.'+name+'_bytes' for name in ('phys_footprint','resident','virtual','compressed',
          'anonymous','resident_private','resident_shared','purgeable','anonymous_peak','wired')}
DISK = {'io.process_disk_read_bytes','io.process_disk_written_bytes'}
NETWORK = {'network.process_rx_bytes','network.process_tx_bytes'}
GPU = {'gpu.device_utilization','gpu.renderer_utilization','gpu.tiler_utilization'}


def _encoded(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False,ensure_ascii=False).encode('utf8')


def _instance(value):
    if not isinstance(value,dict):return None
    native=value.get('value')
    if type(native) is int and native>=0:return _encoded(value)
    if isinstance(native,str) and native.strip() and native.strip().lower() not in ('unknown','none','null'):
        return _encoded(value)
    return None


def _reference(ref,run_id):
    fields={'run_id','source','segment_id','file','offset','length','sha256','source_seq'}
    if type(ref) is not dict or set(ref)!=fields or ref['run_id']!=run_id:
        raise ValueError('invalid evidence reference identity')
    if not isinstance(ref['source'],str) or not isinstance(ref['file'],str) or ref['source'] not in FILES or ref['file'] not in FILES[ref['source']]:
        raise ValueError('unlisted evidence source/file')
    for name in ('segment_id','offset','length','source_seq'):
        value=ref[name]
        if type(value) is not int or not 0<=value<=SAFE_INTEGER:
            raise ValueError('invalid evidence integer')
    if ref['length']==0 or ref['source_seq']==0 or ref['segment_id']>999999:
        raise ValueError('invalid evidence range/sequence')
    if ref['offset']+ref['length']>SAFE_INTEGER or not isinstance(ref['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',ref['sha256']):
        raise ValueError('invalid evidence range/hash')


class PointAdmission:
    """One caller; constant state apart from at most 64 active FPS object IDs."""
    def __init__(self,request,target):
        self.config=validate_request(request)['continuous']
        self.target=deepcopy(target)
        if (not target.get('device_id') or not target.get('app_id') or
                type(target.get('process_id')) is not int or target['process_id']<=0 or
                type(target.get('target_generation')) is not int):
            raise ValueError('selected target identity required')
        self.seq=0;self.source_sequences={s:0 for s in SOURCES};self.clocks={};self.objects=set()
        self.binding=_instance(target.get('process_instance'));self.sysmon_binding=None
        self.last_bytes=None;self.failed=False

    def admit(self,envelope,persist):
        if self.failed:raise RuntimeError('point admission poisoned after persistence failure')
        raw=_encoded(envelope)
        if len(raw)>1024**2:raise ValueError('point byte budget exceeded')
        if type(envelope) is not dict or set(envelope)!={'seq','point'} or type(envelope['seq']) is not int:
            raise ValueError('invalid point envelope')
        sequence=envelope['seq']
        if sequence==self.seq-1 and self.last_bytes==raw:return {'durable':True,'duplicate':True}
        if sequence!=self.seq or sequence>=self.config['limits']['max_points']:
            raise ValueError('point sequence/limit exceeded')
        point=envelope['point']
        if (type(point) is not dict or set(point)!={'format','run_id','source','sample','evidence_refs'} or
                point['format']!='ios-continuous-point-v1' or point['run_id']!=self.config['run_id']):
            raise ValueError('invalid point format/run')
        source=point['source']
        if source not in SOURCES or not self.config['sources'][source]['enabled']:
            raise ValueError('disabled/unknown point source')
        sample=point['sample']
        if (not isinstance(sample,dict) or sample.get('sample_id')!=point['run_id']+':'+str(sequence) or
                type(sample.get('index')) is not int or sample['index']!=sequence or
                sample.get('observation_mode')!='metric_update' or sample.get('observation_source')!=source or
                type(sample.get('source_observation_seq')) is not int or
                sample['source_observation_seq']!=self.source_sequences[source]):
            raise ValueError('invalid source observation sequence/identity')
        stamp=sample.get('source_timestamp') or {};value=stamp.get('value')
        if (stamp.get('unit')!='ns' or stamp.get('clock_domain')!='host.perf_counter' or
                type(value) is not int or not 0<=value<2**64 or value<self.clocks.get(source,0)):
            raise ValueError('invalid/regressed host observation clock')
        target=sample.get('target') or {}
        if not isinstance(target,dict) or type(target.get('target_generation')) is not int or any(target.get(k)!=self.target[k] for k in ('device_id','app_id','target_generation')):
            raise ValueError('target context changed')
        binding=_instance(target.get('process_instance'))
        if source=='graphics':
            if target.get('process_id') is not None or target.get('process_instance') is not None:
                raise ValueError('device graphics must not claim a process identity')
        elif (type(target.get('process_id')) is not int or target['process_id']!=self.target['process_id'] or
              (self.binding is not None and binding!=self.binding)):
            raise ValueError('target process instance changed')
        if source=='network' and (binding is None or binding!=self.sysmon_binding):
            raise ValueError('network requires a matching durable Sysmon identity')
        refs=point['evidence_refs']
        if (not isinstance(refs,dict) or set(refs) not in ({'native','derived','projection'},{'native','derived','projection','identity_gate'}) or
                any(not isinstance(refs[k],list) or not 1<=len(refs[k])<=16 for k in ('native','derived'))):
            raise ValueError('missing/big evidence reference groups')
        all_refs=refs['native']+refs['derived']+[refs['projection']]
        for ref in all_refs:
            _reference(ref,point['run_id'])
            if ref['source']!=source:raise ValueError('point evidence belongs to another source')
        if refs['projection']['file']!='projections.jsonl':raise ValueError('invalid projection reference')
        if source=='network':
            gate=refs.get('identity_gate');_reference(gate,point['run_id'])
            if (gate['source'],gate['file'])!=('sysmon','target-liveness.jsonl'):
                raise ValueError('invalid network identity gate')
        elif 'identity_gate' in refs:raise ValueError('unexpected cross-source identity gate')
        metrics=sample.get('metrics');new_objects=set(self.objects)
        if not isinstance(metrics,dict) or not 1<=len(metrics)<=64:raise ValueError('missing/big metric set')
        for key,metric in metrics.items():
            if not isinstance(key,str) or not isinstance(metric,dict) or any(k not in metric for k in ('value','unit','scope','source','semantic_status','quality')):
                raise ValueError('missing metric semantics')
            if any(not isinstance(metric[k],str) or not metric[k] for k in ('source','semantic_status')):
                raise ValueError('missing metric provenance')
            if source=='app_frames':
                group=metric.get('render_object')
                if (not re.fullmatch(r'fps\.object_[a-f0-9]{12}',key) or not isinstance(group,list) or len(group)!=5 or
                        type(group[0]) is not int or group[0]!=self.target['process_id']):
                    raise ValueError('invalid process FPS object')
                new_objects.add(key);unit,scope='fps','process'
            elif source=='sysmon':
                if key not in MEMORY|DISK|{'cpu.process_percent_of_core'}:raise ValueError('invalid Sysmon metric')
                unit,scope=('%' if key.startswith('cpu.') else 'bytes'),'process'
            elif source=='network':
                if key not in NETWORK or metric.get('statistic')!='cumulative_counter':raise ValueError('invalid network metric/counter')
                unit,scope='bytes','process'
            else:
                if key not in GPU|{'fps'}:raise ValueError('invalid graphics metric')
                unit,scope=('fps','display') if key=='fps' else ('%','device')
            if (metric['unit'],metric['scope'])!=(unit,scope):raise ValueError('metric scope/unit mismatch')
            number=metric['value']
            if number is None:
                if not isinstance(metric.get('reason'),str) or not metric['reason']:raise ValueError('missing metric reason')
            elif (type(number) not in (int,float) or not 0<=number<2**64 or not math.isfinite(number) or
                  (unit=='bytes' and type(number) is not int) or (key in GPU and number>100)):
                raise ValueError('invalid metric value; missing values must be explicit')
        if len(new_objects)>64:raise ValueError('FPS object residency exceeded')
        try:
            ack=persist(deepcopy(sample),deepcopy(refs))
            if not isinstance(ack,dict) or ack.get('durable') is not True:raise RuntimeError('persistence did not confirm durability')
        except BaseException:
            self.failed=True;raise
        self.seq+=1;self.source_sequences[source]+=1;self.clocks[source]=value;self.objects=new_objects
        if source!='graphics' and self.binding is None and binding is not None:self.binding=binding
        if source=='sysmon' and binding is not None:self.sysmon_binding=binding
        self.last_bytes=raw
        return {'durable':True,'duplicate':False}
