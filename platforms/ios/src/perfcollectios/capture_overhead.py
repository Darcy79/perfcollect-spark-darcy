"""Bounded diagnostics from already-read packets; no device discovery or I/O.

Callers persist the original packet first and supply its reference. This module
does not open a DVT, enumerate processes, sample the OS, or change sampling rates.
"""
from contextlib import contextmanager
import copy
import math
import json
import threading
import time

from .activity_stages import StageTimings
from .stream_cpu import cpu_observation

SOURCES=('app_frames','sysmon','network','graphics')
STAGES=('read_decode','serialize','raw_fsync','derive','projection_fsync','ACK','seal','metadata')
IDENTITY_FIELDS=('uniqueID','startAbsTime')
SYSTEM_CPU_FIELDS=('CPU_TotalLoad','CPU_UserLoad','CPU_SystemLoad','CPU_NiceLoad')


def _number(value):
    try:return type(value) in (int,float) and math.isfinite(value) and value>=0
    except OverflowError:return False


def _identity(row):
    result={key:row[key] for key in IDENTITY_FIELDS if row.get(key) is not None}
    if not result or any(type(v) not in (int,str) or (type(v) is str and not 1<=len(v)<=128)
        or (type(v) is int and not 0<=v<2**64) for v in result.values()):
        return None
    return result


def _missing(reason,status='not_measurable'):
    return {'value':None,'status':status,'reason':reason}


class SysmonOverhead:
    """Select only explicit, independently identified PIDs from existing rows.

    A service name or CPU rank is not evidence of attribution. Bindings must
    come from the existing identity discovery, carry its reference, and be
    matched against native identity fields on every process-bearing packet.
    """
    def __init__(self,bindings=()):
        if len(bindings)>17:raise ValueError('At most app plus 16 explicitly identified services')
        self.bindings={};self.seen=set()
        for item in bindings:
            if (type(item) is not dict or set(item)!={'pid','role','label','instance','identity_ref'} or
                type(item['pid']) is not int or item['pid']<=0 or item['pid'] in self.bindings or
                item['role'] not in ('app','collector_service') or
                not isinstance(item['label'],str) or not 1<=len(item['label'])<=128 or
                type(item['instance']) is not dict or set(item['instance'])-set(IDENTITY_FIELDS) or
                _identity(item['instance'])!=item['instance'] or not item['identity_ref']):
                raise ValueError('Explicit bounded identity binding with evidence required')
            self.bindings[item['pid']]={**item,'instance':dict(item['instance'])}
            if type(item['identity_ref']) is not dict or len(json.dumps(item['identity_ref'],allow_nan=False).encode())>4096:
                raise ValueError('Bounded structured identity evidence required')
            self.bindings[item['pid']]['identity_ref']=json.loads(json.dumps(item['identity_ref'],allow_nan=False))

    def extract(self,row,attributes,*,observed_host_perf_ns,packet_ref):
        if type(row) is not dict or not packet_ref:raise ValueError('Persisted native packet and reference required')
        if type(observed_host_perf_ns) is not int or observed_host_perf_ns<0:raise ValueError('Host observation timestamp required')
        if (type(attributes) is not list or len(attributes)>256 or len(set(attributes))!=len(attributes)
            or any(type(name) is not str or len(name)>128 for name in attributes)):
            raise ValueError('Invalid process schema')
        result={'format':'ios-collector-overhead-observation-v1','source':'sysmon',
            'observed_host_perf_ns':observed_host_perf_ns,'packet_ref':packet_ref,
            'additional_device_requests':0,'processes':[],
            'service_identification':{'bound_services':sum(b['role']=='collector_service' for b in self.bindings.values()),
                'unidentified_services':'not_measurable; no name guessing or extra process scan'},
            'system_cpu':_missing('SystemCPUUsage not present in this packet','not_updated'),
            'device_temperature':_missing('No reviewed temperature field/source in this diagnostic'),
            'independent_App_FPS':_missing('Requires external HUD/control; Activity cannot prove its own zero overhead'),
            'device_memory_total':_missing('Process memory is not summed into whole-device usage')}
        if 'SystemCPUUsage' in row:
            cpu=row['SystemCPUUsage'];warm=type(cpu) is dict and any(
                type(cpu.get(k)) in (int,float) and cpu[k]<0 for k in SYSTEM_CPU_FIELDS)
            values={}
            for key in SYSTEM_CPU_FIELDS:
                raw=cpu.get(key) if type(cpu) is dict else None
                valid=_number(raw)
                values[key]={'value':raw if valid and not warm else None,
                    'native_value':raw if _number(raw) or (type(raw) in (int,float) and -1<=raw<0) else None,
                    'unit':'native_unknown','normalised_percent':None,
                    'status':'warming_up' if warm else 'unverified_scale' if valid else 'not_measurable',
                    'reason':'Negative native load sentinel in this window' if warm else
                        'Raw load retained; no reviewed denominator/percent conversion' if valid else 'Absent or invalid native CPU load'}
            result['system_cpu']={'status':'warming_up' if warm else 'raw_observed_unverified_scale' if type(cpu) is dict and any(_number(cpu.get(k)) for k in SYSTEM_CPU_FIELDS) else 'not_measurable',
                'fields':values,'CPUCount':row.get('CPUCount') if type(row.get('CPUCount')) is int and row['CPUCount']>0 else None,
                'native_window':{k:row.get(k) if type(row.get(k)) is int else None for k in ('StartMachAbsTime','EndMachAbsTime')},
                'process_cpu_comparable':False}
        if 'Processes' not in row:return result
        processes=row['Processes']
        if type(processes) is not dict:raise ValueError('Invalid Processes mapping')
        for pid,binding in self.bindings.items():
            output={k:copy.deepcopy(binding[k]) for k in ('pid','role','label','instance','identity_ref')}
            native=processes.get(pid,processes.get(str(pid)))
            identity_status='matched'
            if pid in processes and str(pid) in processes:identity_status='ambiguous_pid'
            elif native is None:identity_status='not_in_packet'
            elif not isinstance(native,(list,tuple)) or len(native)!=len(attributes):identity_status='invalid_schema'
            else:
                decoded=dict(zip(attributes,native))
                if decoded.get('pid')!=pid or type(decoded.get('pid')) is not int:identity_status='pid_mismatch'
                elif _identity(decoded) is None or any(decoded.get(k)!=v for k,v in binding['instance'].items()):identity_status='identity_changed_or_unavailable'
            output['identity_status']=identity_status
            if identity_status!='matched':
                output.update(cpu=_missing(identity_status),phys_footprint_bytes=_missing(identity_status),resident_bytes=_missing(identity_status))
            else:
                first=pid not in self.seen;self.seen.add(pid)
                cpu=cpu_observation(decoded,row,first_snapshot=first)
                output['cpu']={'value':cpu['native_value'] if cpu['status']=='available' else None,
                    'unit':'%','scale':'percent_of_one_core','status':cpu['status'],'reason':cpu['reason'],'native_window':cpu['native_window']}
                for native_key,key in [('physFootprint','phys_footprint_bytes'),('memResidentSize','resident_bytes')]:
                    value=decoded.get(native_key)
                    output[key]={'value':value,'unit':'bytes','status':'available'} if type(value) is int and 0<=value<2**64 else _missing('Absent/invalid '+native_key)
            result['processes'].append(output)
        return result


class PipelineOverhead:
    """Fixed per-source counters and wall/thread CPU timing, not a GIL profiler."""
    def __init__(self):
        self.lock=threading.Lock();self.wall=StageTimings();self.thread_cpu=StageTimings()
        self.sources={source:{'received':0,'archived':0,'derived':0,'received_bytes':0,'archived_bytes':0,
            'derived_bytes':0,'first_host_perf_ns':None,'last_host_perf_ns':None,'backlog_messages_peak':0,
            'rate_baseline_received':None,'rate_baseline_received_bytes':None,
            'observations':0,'first_observation_perf_ns':None,'last_observation_perf_ns':None,
            'backlog_bytes_peak':0,'oldest_pending_age_peak_ns':None,'ingress_messages_peak':None,'ingress_bytes_peak':None}
            for source in SOURCES}

    def observation(self,source,source_observation_seq,observed_host_perf_ns):
        if source not in SOURCES or type(source_observation_seq) is not int or type(observed_host_perf_ns) is not int or observed_host_perf_ns<0:
            raise ValueError('Explicit source observation sequence and host time required')
        with self.lock:
            state=self.sources[source]
            if source_observation_seq!=state['observations']:raise ValueError('Observation sequence gap or duplicate')
            if state['last_observation_perf_ns'] is not None and observed_host_perf_ns<state['last_observation_perf_ns']:
                raise ValueError('Observation host time regression')
            if state['first_observation_perf_ns'] is None:state['first_observation_perf_ns']=observed_host_perf_ns
            state['last_observation_perf_ns']=observed_host_perf_ns;state['observations']+=1

    @contextmanager
    def span(self,source,stage,seq=None):
        if source not in SOURCES or stage not in STAGES:raise ValueError('Unknown finite timing stage/source')
        wall=time.perf_counter_ns();cpu=time.thread_time_ns()
        try:yield
        finally:
            self.thread_cpu.observe(source+'.'+stage,time.thread_time_ns()-cpu,seq=seq,start=wall)
            self.wall.observe(source+'.'+stage,time.perf_counter_ns()-wall,seq=seq,start=wall)

    def progress(self,source,*,received,archived,derived,received_bytes,archived_bytes,derived_bytes,
                 observed_host_perf_ns,oldest_pending_age_ns=None,ingress_messages=None,ingress_bytes=None):
        values=(received,archived,derived,received_bytes,archived_bytes,derived_bytes,observed_host_perf_ns)
        if source not in SOURCES or any(type(v) is not int or v<0 for v in values):raise ValueError('Nonnegative counters/times required')
        if any(v is not None and (type(v) is not int or v<0) for v in (oldest_pending_age_ns,ingress_messages,ingress_bytes)):
            raise ValueError('Measured ages and queue sizes must be nonnegative or unknown')
        if not 0<=derived<=archived<=received or not 0<=derived_bytes<=archived_bytes<=received_bytes:raise ValueError('Progress confirmation order')
        with self.lock:
            state=self.sources[source]
            for key,value in zip(('received','archived','derived','received_bytes','archived_bytes','derived_bytes'),values):
                if value<state[key]:raise ValueError('Counter regression')
            if state['last_host_perf_ns'] is not None and observed_host_perf_ns<state['last_host_perf_ns']:raise ValueError('Host observation regression')
            if received>state['received']:
                if state['first_host_perf_ns'] is None:
                    state.update(first_host_perf_ns=observed_host_perf_ns,rate_baseline_received=received,
                                 rate_baseline_received_bytes=received_bytes)
                state['last_host_perf_ns']=observed_host_perf_ns
            state.update(received=received,archived=archived,derived=derived,received_bytes=received_bytes,
                         archived_bytes=archived_bytes,derived_bytes=derived_bytes)
            for key,value in [('backlog_messages_peak',received-derived),('backlog_bytes_peak',received_bytes-derived_bytes),
                ('oldest_pending_age_peak_ns',oldest_pending_age_ns),('ingress_messages_peak',ingress_messages),('ingress_bytes_peak',ingress_bytes)]:
                if value is not None:state[key]=value if state[key] is None else max(state[key],value)

    def snapshot(self):
        with self.lock:result={source:dict(value) for source,value in self.sources.items()}
        for state in result.values():
            duration=(state['last_host_perf_ns']-state['first_host_perf_ns'])/1e9 if state['first_host_perf_ns'] is not None else 0
            state['actual_message_hz']=(state['received']-state['rate_baseline_received'])/duration if duration>0 else None
            state['actual_payload_bytes_per_s']=(state['received_bytes']-state['rate_baseline_received_bytes'])/duration if duration>0 else None
            obs_duration=(state['last_observation_perf_ns']-state['first_observation_perf_ns'])/1e9 if state['first_observation_perf_ns'] is not None else 0
            state['actual_observation_hz']=(state['observations']-1)/obs_duration if obs_duration>0 else None
            state['observation_cadence_domain']='host.perf_counter; not inferred native sampling cadence'
            # Byte throughput needs measured coverage before the first payload;
            # do not silently charge the first payload to a shorter interval.
            state['received_bytes_total']=state['received_bytes']
            state['rate_window_s']=duration if duration>0 else None
        return {'format':'ios-pipeline-overhead-v1','sources':result,'wall':self.wall.snapshot(),
            'thread_cpu':self.thread_cpu.snapshot(),
            'interpretation':'Wall-minus-thread-CPU includes scheduling/GIL/I/O; it does not identify the cause by itself',
            'device_overhead_conclusion':'not_measured','external_host_process_observer':'owned_by_public_explicit_PID_observer'}
