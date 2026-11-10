"""Network observations are device metadata, not chart samples."""
from copy import deepcopy
KIND='ios_network_state_v1'

def validate(observation, seq, previous=None):
    if not isinstance(observation,dict):raise ValueError('Missing network observation')
    stamp=observation.get('attempt_finished_perf_ns');observed=observation.get('observed_host_perf_ns')
    if (observation.get('format')!='perfcollectios-network-state-observation-v1' or
        type(observation.get('point_seq')) is not int or observation['point_seq']!=seq or not 0<=seq<2160 or
        type(stamp) is not int or not 0<=stamp<2**64 or (previous is not None and stamp<=previous) or
        observation.get('clock_domain')!='host.perf_counter' or observation.get('unit')!='ns' or
        observation.get('scope')!='device' or observation.get('state') not in ('wifi','cellular','unknown') or
        (observed is not None and (type(observed) is not int or observed!=stamp))):
        raise ValueError('Invalid network state identity/clock')
    if observation['state']!='unknown' and (observation.get('availability')!='supported' or observed is None):
        raise ValueError('Network state requires supported observation')
    return stamp

def device_state(observation):
    state=observation['state']
    return {'state':state,'display_label':{'wifi':'Wi-Fi','cellular':'蜂窝网络','unknown':'网络未获取'}[state],
            'observed_at':{'clock_domain':'host.perf_counter','unit':'ns','value':observation.get('observed_host_perf_ns')},
            'source':observation.get('source'),'semantics':observation.get('basis')}
