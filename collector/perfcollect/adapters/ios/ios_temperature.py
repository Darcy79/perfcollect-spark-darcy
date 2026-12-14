"""Device temperature projection, separate from process-source ACK accounting."""
from copy import deepcopy
import math

KIND = 'ios_temperature_point_v1'
KEY = 'temperature.battery_c'


def project(observation, session_id, target):
    seq=observation.get('point_seq');stamp=observation.get('host_observed_perf_ns')
    if (observation.get('format')!='perfcollectios-temperature-observation-v1' or
            type(seq) is not int or not 0<=seq<4320 or type(stamp) is not int or not 0<=stamp<2**64):
        raise ValueError('Invalid temperature identity/clock')
    metrics=observation.get('metrics')
    if not isinstance(metrics,dict) or set(metrics)-{KEY}:raise ValueError('Unexpected temperature metric')
    metric=deepcopy(metrics.get(KEY))
    if metric is None:
        metric={'value':None,'unit':'c','scope':'device','source':'pymobiledevice3.diagnostics.get_battery',
                'semantic_status':'unavailable','quality':'unavailable',
                'reason':str(observation.get('reason') or 'Temperature unavailable')[:512]}
    if (metric.get('unit')!='c' or metric.get('scope')!='device' or
            not all(metric.get(k) for k in ('source','semantic_status','quality'))):
        raise ValueError('Invalid temperature semantics')
    value=metric.get('value')
    if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or not -100<=value<=200):
        raise ValueError('Invalid temperature value')
    device_target={k:deepcopy(target[k]) for k in ('device_id','app_id','target_generation')}
    device_target.update(process_id=None,process_instance=None)
    return {'sample_id':session_id+':temperature:'+str(seq),'index':seq,
            'observation_mode':'metric_update','observation_source':'temperature',
            'source_observation_seq':seq,'source_timestamp':{'value':stamp,'unit':'ns','clock_domain':'host.perf_counter'},
            'target':device_target,'metrics':{KEY:metric}}


def validate_payload(payload,session_id,target,seq,previous):
    observation=payload.get('observation')
    if not isinstance(observation,dict):raise ValueError('Missing temperature observation')
    sample=project(observation,session_id,target)
    if observation['point_seq']!=seq or payload.get('samples')!=[sample]:
        raise ValueError('Temperature sequence/projection changed')
    stamp=sample['source_timestamp']['value']
    if previous is not None and stamp<=previous:raise ValueError('Temperature clock regressed')
    return stamp
