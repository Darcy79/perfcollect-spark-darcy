"""Per-source semantics over fsynced segmented native evidence."""
from collections import deque
import hashlib
import json
import math
import threading
import time
from .continuous_codec import decode,encode,packed,validate_native
from .continuous_native import ContinuousDecoder
from .continuous_storage import DERIVED
from . import native_activity_decoder as native,frame_presented_stats as stats,activity_frame_probe as probe
from .stream_cpu import CpuCounterContinuity,SystemCpuWindows,cpu_observation,cpu_metric
from .projection import sysmon_cpu_count_field
from .stream_process_fields import ProcessActivity,process_observation,process_metrics
from .graphics_source import graphics_observation
from .graphics_gpu import utilization_metrics
from .network_source import _counter_state,_native_time,_source_deltas


class SysmonProjectionError(ValueError):
    """A native sample or target failure with a still-usable evidence writer."""


def gauge(value,unit,source,*,scope='process',statistic='gauge',reason=None):
    valid=(type(value) in (int,float) and math.isfinite(value) and value>=0 and (unit!='bytes' or type(value) is int))
    return {'value':value if valid else None,'unit':unit,'scope':scope,'source':source,'source_version':'continuous-metrics-1',
        'statistic':statistic,'availability':'supported' if valid else 'temporarily_unavailable',
        'semantic_status':'source_defined_unverified','quality':{'status':'unverified' if valid else 'missing'},
        'reason':reason or ('Native observation; no calibration assumed' if valid else 'Native value absent or invalid')}


class Binding:
    def __init__(self,target,*,network_recheck_s=0):
        self.target=dict(target);self.native_instance=None;self.identity_gate=None;self.sysmon_observed=False;self.last_process_observed=None;self.sysmon_missing_since=None
        self.first_sysmon_confirmed_host_perf_ns=None
        self.network_recheck_ns=int(network_recheck_s*1e9)
        self._network_condition=threading.Condition()
        self._network_stopping=False
        self._network_epoch=0
        self._network_rechecks=deque(maxlen=8)
        self._network_history_floor=None
    def update(self,decoded,source,seq):
        if type(decoded.get('pid')) is not int or decoded['pid']!=self.target['process_id']:raise SysmonProjectionError('Sysmon PID changed')
        instance={k:decoded[k] for k in ('uniqueID','startAbsTime') if type(decoded.get(k)) is int and decoded[k]>=0}
        if self.native_instance is not None and instance!=self.native_instance:raise SysmonProjectionError('Selected Sysmon instance changed or unavailable')
        if instance and self.native_instance is None:
            self.native_instance=instance
            key='uniqueID' if 'uniqueID' in instance else 'startAbsTime'
            observed={'field':key,'value':instance[key],'source':'sysmon'}
            if self.target.get('process_instance') is None:self.target={**self.target,'process_instance':observed}
            self.identity_gate=source.append_derived('target-liveness.jsonl',{'pid':decoded['pid'],
                'native_instance':instance,'process_instance':self.target.get('process_instance')},seq)
        if self.first_sysmon_confirmed_host_perf_ns is None:
            self.first_sysmon_confirmed_host_perf_ns=time.perf_counter_ns()
        self.sysmon_observed=True

    def note_sysmon_missing(self,observed):
        with self._network_condition:
            self.sysmon_missing_since=observed

    def note_sysmon_seen(self,observed,source,seq):
        gap=self.sysmon_missing_since
        proof=None
        if gap is not None and self.network_recheck_ns and (self.native_instance or {}).get('startAbsTime',0)>0:
            proof=source.append_derived('target-liveness.jsonl',{
                'kind':'network_identity_reconfirmed','pid':self.target['process_id'],
                'native_instance':self.native_instance,'process_instance':self.target.get('process_instance'),
                'missing_since_host_perf_ns':gap,'observed_host_perf_ns':observed},seq)
        with self._network_condition:
            if gap is not None:
                if proof is None:self._network_epoch+=1
                if len(self._network_rechecks)==self._network_rechecks.maxlen:
                    self._network_history_floor=self._network_rechecks[0][1]
                self._network_rechecks.append((gap,observed,proof,self._network_epoch))
            self.sysmon_missing_since=None
            self.last_process_observed=observed
            if gap is not None:self._network_condition.notify_all()

    def close_network_waits(self):
        with self._network_condition:
            self._network_stopping=True
            self._network_condition.notify_all()

    def network_identity(self,observed):
        # This wait owns just the current reply on the network's serial stage
        # worker. Sysmon has a different stage worker and can fsync its proof.
        deadline=observed+self.network_recheck_ns
        with self._network_condition:
            while True:
                if self._network_history_floor is not None and observed<self._network_history_floor:return None
                for begin,end,proof,epoch in reversed(self._network_rechecks):
                    if begin<=observed<end:
                        return (epoch,proof) if proof is not None and end<=deadline else None
                gap=self.sysmon_missing_since
                if gap is None or observed<gap:
                    previous=self.last_process_observed
                    return ((self._network_epoch,self.identity_gate) if previous is not None
                            and observed-previous<5_000_000_000 else None)
                remaining=(deadline-time.perf_counter_ns())/1e9
                if (self._network_stopping or remaining<=0
                        or (self.native_instance or {}).get('startAbsTime',0)<=0):
                    return None
                self._network_condition.wait(remaining)


class Projector:
    def __init__(self,source,binding,*,process_attrs=(),overhead=None,meter=None,synthetic=False,on_projection=None,activity=True,native_sysmon=False,
                 network_attribution=None):
        self.source=source;self.binding=binding;self.attrs=list(process_attrs);self.overhead=overhead
        self.on_projection=on_projection;self.meter=meter;self.synthetic=synthetic;self.first=True;self.previous_network={};self.frame=None;self.current=None;self.oldest_pending=None
        self.source_unavailable=None;self.network_replies=0;self.network_empty_replies=0
        self.network_attribution=None
        self.network_deltas=None
        if network_attribution is not None:
            from .wechat_network import MainProcessDeltas
            self.network_attribution={key:network_attribution[key] for key in (
                'format','status','scope','coverage','host_total_available','miniapp_attribution')}
            self.network_deltas=MainProcessDeltas()
        self.sysmon_cpu_context=None
        self.system_cpu=None
        if source.source=='sysmon':
            policy=source.archive.config
            wait_ns=2_000_000*policy['sources']['sysmon']['interval_ms']
            freshness=policy.get('freshness')
            if freshness:
                # Reserve time for ordinary delivery before its freshness limit.
                wait_ns=min(wait_ns,int(.5e9*min(freshness['max_observation_to_ack_s'],
                                                freshness['max_oldest_pending_age_s'])))
            self.system_cpu=SystemCpuWindows(wait_ns=wait_ns)
        self.sysmon_anchor=None
        self.sysmon_end_reason='Sysmon stopped before system CPU pairing completed'
        self.cpu_counter=CpuCounterContinuity() if source.source=='sysmon' else None
        self.process_activity=ProcessActivity() if source.source=='sysmon' else None
        self.sysmon_missing_count=0;self.sysmon_missing_since=None
        self.sysmon_failure=None
        self.sysmon_decoder=None
        if native_sysmon and source.source=='sysmon':
            from .sysmon_compact import CompactSysmon
            self.sysmon_decoder=CompactSysmon([binding.target['process_id'], *(overhead.bindings if overhead else ())])
        if source.source=='app_frames' and activity:self.frame=Frames(self)
    def publish(self,metrics,entry,native_window=None,native_timestamp=None,derived_ref=None,prior_observation_ref=None,
                *,payload=None,identity_gate=None,system_observation_refs=()):
        source=self.source;seq=entry['source_seq'];target=dict(self.binding.target)
        if source.source=='graphics':target.update(process_id=None,process_instance=None,attribution={'scope':'device_and_display','selected_app_context_only':True})
        sample={'sample_id':'unassigned','index':-1,'target':target,'observation_mode':'metric_update',
            'observation_source':source.source,'source_observation_seq':source.observations,
            'source_timestamp':{'value':entry['observed_host_perf_ns'],'unit':'ns','clock_domain':'host.perf_counter'},
            'native_window':native_window,'native_timestamp':native_timestamp,'metrics':metrics}
        if payload is not None:sample['payload']=payload
        sample['provenance']='synthetic_fixture' if self.synthetic else 'device_capture'
        if self.synthetic:
            sample['metrics']={key:{**value,'native_source':value['source'],'source':'synthetic_fixture',
                'semantic_status':'synthetic_only'} for key,value in metrics.items()}
        observation_refs=[entry['native_ref']]
        if prior_observation_ref is not None:observation_refs.append(prior_observation_ref)
        for ref in system_observation_refs:
            if ref is not None and ref not in observation_refs:observation_refs.append(ref)
        observation_key='observations' if source.archive.config.get('schema_version',1)==2 else 'native'
        refs={observation_key:observation_refs,'derived':[derived_ref] if derived_ref else [entry['native_ref']]}
        if source.source=='network':refs['identity_gate']=identity_gate or self.binding.identity_gate
        value={'format':'ios-continuous-point-v2' if source.archive.config.get('schema_version',1)==2 else 'ios-continuous-point-v1','run_id':source.archive.config['run_id'],'source':source.source,
            'source_seq':seq,'sample':sample,'evidence_refs':refs}
        source.append_derived('projections.jsonl',value,seq);source.observations+=1
        if self.on_projection is not None:self.on_projection()
        if self.meter:self.meter.observation(source.source,sample['source_observation_seq'],entry['observed_host_perf_ns'])
    def process(self,entry):
        self.current=entry;self.oldest_pending=entry['observed_host_perf_ns']
        if self.source.source=='app_frames':
            if entry['kind']=='data':self.frame.feed(entry['_payload'],entry)
            else:
                packet=entry['_direct_decoded'] if '_direct_decoded' in entry else decode(entry['decoded_payload'])
                self.frame.mapping_notice(probe._time_mapping_from_decoded(packet),entry['source_seq'],entry)
            self.frame.flush_events()
        else:
            if '_direct_packet' in entry:
                packet=entry['_direct_decoded'] if '_direct_decoded' in entry else entry['_direct_packet']
                stored={'kind':entry['kind']}
            else:
                stored=json.loads(entry['_payload']);packet=decode(stored['decoded_payload'])
            if self.source.source=='sysmon':
                self.process_sysmon(packet,entry,stored['kind'])
            elif self.source.source=='network':self.network(packet,entry)
            else:self.graphics(packet,entry)
        self.source.commit_derived(entry);self.oldest_pending=None
        if self.frame:
            self.source.continuity={'VM_reset':False,'parameter_records_pending':len(self.frame.expected),
                'orphan_parameters':len(self.frame.orphans),'active_windows':len(self.frame.pending),
                'clock_mapping':self.frame.collector.mapping,'C_metrics':self.frame.decoder.metrics(),
                'descriptor_epochs':[{'identity_hash':stats.sha(stats.encode(stats.raw(list(identity)))),
                    'epoch':self.frame.descriptor_epochs.get(identity,0),'descriptor_sha256':digest}
                    for identity,digest in self.frame.descriptors.items()]}
        else:
            self.source.continuity={'warmup_finished':not self.first,'network_counter_baselines':dict(self.previous_network)}
            if self.source.source=='sysmon':self.source.continuity.update(
                consecutive_missing_snapshots=self.sysmon_missing_count,missing_since_host_perf_ns=self.sysmon_missing_since,
                missing_snapshot_limit=3,missing_duration_limit_ns=5_000_000_000)
            if self.source.source=='network':self.source.continuity.update(network_replies=self.network_replies,
                consecutive_empty_replies=self.network_empty_replies,source_unavailable=self.source_unavailable,
                first_reply_quarantine_limit=1,consecutive_empty_reply_limit=3)
    def process_sysmon(self,packet,entry,kind):
        if self.sysmon_failure is None:
            try:
                if type(packet) is bytes:
                    projected=None
                    if self.sysmon_decoder is not None and '_direct_packet' in entry and kind=='data':
                        projected=self.sysmon_decoder.project(packet)
                    if projected is None:
                        from .app_sync_diagnostic import _decode_packet
                        from bpylist2.archiver import ArchiverError
                        try:
                            packet=_decode_packet(kind,packet)
                            validate_native(packet)
                        except (ArchiverError,ValueError,TypeError,KeyError,IndexError,OverflowError) as exc:
                            raise SysmonProjectionError('Invalid native Sysmon DATA') from exc
                    else:
                        packet=projected
                self.sysmon(packet,entry)
                return
            except SysmonProjectionError as exc:
                # Keep the error receipt across tail packets without retaining
                # the rejected native packet through the exception traceback.
                fault=SysmonProjectionError(str(exc))
        else:
            fault=None
        if fault is not None:
            self._publish_system_settlements(entry,self.system_cpu.expire(None,
                reason='Sysmon target or source failed before system CPU pairing completed'))
        self.source.append_derived(DERIVED['sysmon'],{
            'kind':'sysmon_projection_failed' if fault is not None else 'sysmon_tail_quarantined',
            'reason':str(fault or self.sysmon_failure),'native_ref':entry['native_ref'],
            'published_as_selected_target':False},entry['source_seq'])
        if fault is not None:
            fault._probe_observed_perf_ns=entry['observed_host_perf_ns']
            self.sysmon_failure=fault

    def _publish_system_settlements(self,entry,metrics):
        for metric in metrics:
            ref=self.source.append_derived(DERIVED['sysmon'],{
                'kind':'system_cpu_late_window','system_cpu':metric},entry['source_seq'])
            self.publish({'cpu.system_total_pct':metric},entry,metric.get('native_window',metric['matched_process_window']),
                derived_ref=ref,system_observation_refs=(metric['matched_process_ref'],metric.get('native_ref'),
                                                         metric.get('conflicting_native_ref')))

    def sysmon_expiry_delay(self):
        if self.system_cpu.waiting:
            oldest=min(stamp for _,stamp in self.system_cpu.waiting.values())
            return max(0,(oldest+self.system_cpu.wait_ns-time.perf_counter_ns())/1e9)

    def expire_system_cpu(self):
        self._publish_system_settlements(self.sysmon_anchor,self.system_cpu.expire(time.perf_counter_ns()))

    def sysmon(self,packet,entry):
        rows=packet if isinstance(packet,list) else [packet]
        if len(rows)>128:raise SysmonProjectionError('Sysmon batch bound')
        if any(type(row) is not dict for row in rows):raise SysmonProjectionError('Sysmon native row type')
        target=self.binding.target
        target_key=target['process_id'],target.get('target_generation')
        if self.system_cpu.target is not None and self.system_cpu.target!=target_key:
            self._publish_system_settlements(entry,self.system_cpu.expire(None,reason='Sysmon target changed before pairing'))
        if 'native_ref' in entry:
            self.sysmon_anchor={key:entry[key] for key in ('source_seq','native_ref','observed_host_perf_ns')}
        if self.system_cpu.stage(rows,entry,target_key):
            self._publish_system_settlements(entry,self.system_cpu.resolve_waiting(entry.get('observed_host_perf_ns',0)))
        elif self.system_cpu.waiting:
            self._publish_system_settlements(entry,self.system_cpu.expire(entry['observed_host_perf_ns']))
        for row in rows:
            if self.overhead and ('Processes' in row or 'SystemCPUUsage' in row):
                diagnostic=self.overhead.extract(row,self.attrs,observed_host_perf_ns=entry['observed_host_perf_ns'],packet_ref=entry['native_ref'])
                self.source.append_derived(DERIVED['sysmon'],{'kind':'collector_overhead','diagnostic':diagnostic},entry['source_seq'])
            if 'SystemCPUUsage' in row or 'CPUCount' in row:
                count=row.get('CPUCount')
                usage=row.get('SystemCPUUsage')
                load={}
                for key in ('CPU_TotalLoad','CPU_UserLoad','CPU_SystemLoad','CPU_NiceLoad'):
                    value=usage.get(key) if type(usage) is dict else None
                    valid=(type(value) is int and -(2**63)<=value<2**64) or (type(value) is float and math.isfinite(value))
                    load[key]=value if valid else None
                self.sysmon_cpu_context={
                    'cpu_count':count if type(count) is int and 0<count<=4096 else None,
                    'enabled_cpus':row.get('EnabledCPUs') if type(row.get('EnabledCPUs')) is int else None,
                    'system_cpu_usage':load,
                    'system_cpu_unit':'native_unknown','system_cpu_percent':None,
                    'source':'pymobiledevice3.sysmontap.SystemCPUUsage',
                    'core_count_source':'pymobiledevice3.sysmontap.CPUCount',
                    'observed_host_perf_ns':entry['observed_host_perf_ns'],'native_ref':entry['native_ref'],
                    'reason':'Raw system load scale is unverified; CPUCount is the device-reported denominator'}
            if 'Processes' not in row:continue
            processes=row['Processes'];pid=self.binding.target['process_id']
            if type(processes) is not dict:raise SysmonProjectionError('Sysmon Processes schema')
            if pid in processes and str(pid) in processes:raise SysmonProjectionError('Ambiguous selected PID')
            values=processes.get(pid,processes.get(str(pid)))
            if pid not in processes and str(pid) not in processes:
                self.sysmon_missing_count+=1
                if self.sysmon_missing_since is None:
                    self.sysmon_missing_since=entry['observed_host_perf_ns']
                    self.binding.note_sysmon_missing(self.sysmon_missing_since)
                elapsed=entry['observed_host_perf_ns']-self.sysmon_missing_since
                self.source.append_derived(DERIVED['sysmon'],{
                    'kind':'selected_process_missing','selected_pid':pid,
                    'consecutive_missing_snapshots':self.sysmon_missing_count,
                    'missing_snapshot_limit':3,'missing_duration_limit_ns':5_000_000_000,
                    'native_ref':entry['native_ref'],'observed_host_perf_ns':entry['observed_host_perf_ns'],
                    'native_instance':self.binding.native_instance,'published_as_selected_target':False},entry['source_seq'])
                if self.sysmon_missing_count>=3 or elapsed>=5_000_000_000:
                    raise SysmonProjectionError('Selected PID persistently missing in Sysmon snapshots')
                continue
            if self.sysmon_missing_count and (self.binding.native_instance is None or
                entry['observed_host_perf_ns']-self.sysmon_missing_since>=5_000_000_000):
                raise SysmonProjectionError('Selected Sysmon instance cannot resume within missing bound')
            if not isinstance(values,list) or len(values)!=len(self.attrs):raise SysmonProjectionError('Sysmon process field count')
            decoded=dict(zip(self.attrs,values));self.binding.update(decoded,self.source,entry['source_seq'])
            missing_snapshots=self.sysmon_missing_count
            self.sysmon_missing_count=0;self.sysmon_missing_since=None
            self.binding.note_sysmon_seen(entry['observed_host_perf_ns'],self.source,entry['source_seq'])
            cpu=cpu_observation(decoded,row,first_snapshot=self.first);self.first=False
            if missing_snapshots:
                cpu['preceding_missing_selected_process_snapshots']=missing_snapshots
                if cpu['status']=='temporarily_unavailable':
                    cpu['reason']='Native CPU value is null on the first snapshot after a selected-process gap'
            cpu['device_cpu_context']=self.sysmon_cpu_context
            count=self.sysmon_cpu_context.get('cpu_count') if self.sysmon_cpu_context else None
            recovery=self.cpu_counter.observe(cpu,entry,self.binding.native_instance,count,missing_snapshots=missing_snapshots)
            core_value=cpu['native_value'] if cpu['status']=='available' else None
            if recovery is not None:
                cpu['counter_delta']=recovery
                core_value=recovery['percent_of_one_core']
            capacity_value=core_value/count if count and core_value is not None else None
            cpu['process_percent_of_device_capacity']=capacity_value if capacity_value is not None and 0<=capacity_value<=100 else None
            cpu['device_capacity_formula']='process CPU percent of one core / native CPUCount'
            cpu['device_capacity_semantics']='capacity normalization; device busy-load share remains unverified'
            timing={'requested_interval_ms':self.source.archive.config['sources']['sysmon']['interval_ms'],'actual_sampling':'observed separately'}
            metrics={'cpu.process_percent_of_core':cpu_metric(cpu,synthetic=self.synthetic,source_version='pymobiledevice3/11.32.0',timing=timing),
                'memory.phys_footprint_bytes':gauge(decoded.get('physFootprint'),'bytes','pymobiledevice3.sysmontap.physFootprint')}
            capacity=gauge(cpu['process_percent_of_device_capacity'],'%',
                'pymobiledevice3.sysmontap.cpuUsage/CPUCount',statistic='derived_capacity_normalization',
                reason=('Native process percent of one core divided by native CPUCount' if cpu['process_percent_of_device_capacity'] is not None else
                    cpu['reason'] if cpu['status']!='available' else 'CPUCount is missing or normalization is outside 0..100'))
            capacity.update(display_name='Process CPU (device capacity = 100%)',
                scale='percent_of_device_capacity',cpu_count=count,
                cpu_count_source='pymobiledevice3.sysmontap.CPUCount',
                cpu_count_observation=sysmon_cpu_count_field(self.sysmon_cpu_context),
                native_window=cpu['native_window'],normalization_formula=cpu['device_capacity_formula'])
            metrics['cpu.process_percent_of_device_capacity']=capacity
            if recovery is not None:
                window={'value':recovery['window_ns']/1e9,'unit':'s','clock_domain':'device.sysmon.procAge'}
                reason='CPU derived from cumulative user and system time across the recorded process-age window'
                metrics['cpu.process_percent_of_core'].update(value=core_value,availability='supported',
                    quality='synthetic' if self.synthetic else 'unverified',reason=reason,
                    measurement_method=recovery['method'],measurement_window=window)
                capacity.update(reason=reason+' divided by native CPUCount',
                    measurement_method=recovery['method'],measurement_window=window)
                capacity['counter_delta']=recovery
            metrics.update(process_metrics(process_observation(decoded,cpu['native_window']),include_memory=True,include_io=False,
                synthetic=self.synthetic,source_version='pymobiledevice3/11.32.0',timing=timing))
            activity, disk_prior=self.process_activity.observe(
                decoded,cpu,entry,self.binding.native_instance,timing['requested_interval_ms'],missing=bool(missing_snapshots))
            metrics.update(activity)
            if self.system_cpu.clock_reset_due(cpu['native_window']):
                self._publish_system_settlements(entry,self.system_cpu.expire(None,reason='Sysmon clock changed before pairing'))
            # After startup, a miss can still receive evidence from the next
            # packet. The process point is delivered without a placeholder.
            system_cpu=self.system_cpu.match(cpu['native_window'],
                process_ref=entry['native_ref'] if self.binding.native_instance and self.system_cpu.warmup is not None else None,
                observed_ns=entry['observed_host_perf_ns'])
            if system_cpu is not None:metrics['cpu.system_total_pct']=system_cpu
            ref=self.source.append_derived(DERIVED['sysmon'],{'decoded_process':encode(decoded),'CPU':cpu,
                'native_window':cpu['native_window'],'process_activity':activity,
                **({'system_cpu':system_cpu} if system_cpu is not None else {'system_cpu_pending':True})},entry['source_seq'])
            self.publish(metrics,entry,cpu['native_window'],derived_ref=ref,
                prior_observation_ref=recovery['begin_ref'] if recovery is not None else disk_prior,
                system_observation_refs=(system_cpu.get('native_ref'),system_cpu.get('conflicting_native_ref')) if system_cpu is not None else ())
    def network(self,packet,entry):
        if not self.binding.identity_gate or not self.binding.native_instance:raise ValueError('Network identity gate unavailable')
        pid=self.binding.target['process_id']
        self.network_replies+=1
        def diagnostic(reason,returned_pid=None,*,unavailable=False):
            if self.network_deltas is not None:
                self.network_deltas.clear()
            value={'kind':'network_source_diagnostic','reason':reason,'selected_pid':pid,
                'returned_pid':returned_pid,'reply_index':self.network_replies,
                'source_seq':entry['source_seq'],'native_ref':entry['native_ref'],
                'observed_host_perf_ns':entry['observed_host_perf_ns'],
                'consecutive_empty_replies':self.network_empty_replies,
                'first_reply_quarantine_limit':1,'consecutive_empty_reply_limit':3,
                'published_as_selected_target':False}
            self.source.append_derived(DERIVED['network'],value,entry['source_seq'])
            if unavailable:self.source_unavailable=value
        if packet is None or packet=={}:
            if self.source_unavailable is not None:
                diagnostic('reply_drained_after_source_unavailable');return
            self.first=False;self.network_empty_replies+=1
            diagnostic('empty_network_reply',unavailable=self.network_empty_replies>=3);return
        # Preserve the reviewed selected-record rule when that PID is present.
        # Only an unmatched, well-formed single-PID reply is local stale data.
        if type(packet) is not dict or str(pid) in packet:
            raise ValueError('Network reply malformed or ambiguous PID map')
        if pid in packet:returned_pid=pid
        elif len(packet)==1:returned_pid=next(iter(packet))
        else:raise ValueError('Network reply malformed or ambiguous PID map')
        record=packet[returned_pid]
        if type(returned_pid) is not int or returned_pid<=0 or type(record) is not dict or type(record.get('pid')) is not int or record['pid']!=returned_pid:
            raise ValueError('Network reply malformed or conflicting PID fields')
        if self.source_unavailable is not None:
            # Drain an already-owned RPC, without admitting/rebinding it.
            # Shape validation above still applies during degraded shutdown.
            diagnostic('reply_drained_after_source_unavailable',returned_pid);return
        self.network_empty_replies=0
        if returned_pid!=pid:
            if self.network_replies==1:
                self.first=False;diagnostic('first_reply_PID_mismatch_quarantined',returned_pid);return
            diagnostic('selected_PID_mismatch_after_first_reply',returned_pid,unavailable=True);return
        record=packet[pid];metrics={};attribution=None;identity_gap=False;identity_gate=None
        if self.network_deltas is not None:
            instance=tuple(sorted(self.binding.native_instance.items()))
            identity=self.binding.network_identity(entry['observed_host_perf_ns'])
            identity_gap=identity is None
            continuity=None
            if identity is not None:
                epoch,identity_gate=identity
                continuity=(instance,epoch)
            attribution={**self.network_attribution, 'members': [{
                'pid':pid, 'native_instance':None if identity_gap else dict(instance),
                'counters':self.network_deltas.update(record, continuity, entry, warmup=self.first)}]}
        for field,key in [('net.rx.bytes','network.process_rx_bytes'),('net.tx.bytes','network.process_tx_bytes')]:
            value,availability,quality,reason=_counter_state(record,field)
            reset=value is not None and field in self.previous_network and value<self.previous_network[field]
            metrics[key]=gauge(None if self.first or identity_gap else value,'bytes','pymobiledevice3.network_statistics.'+field,
                statistic='cumulative_counter',reason='First reply belongs to an earlier sampling window' if self.first else
                'Selected process identity not current in Sysmon' if identity_gap else
                'Native cumulative counter regressed; no rate calculated' if reset else reason)
            metrics[key]['counter_continuity']='reset' if reset else 'initial' if field not in self.previous_network else 'continuous'
            if identity_gap:self.previous_network.pop(field,None)
            elif value is not None:self.previous_network[field]=value
        self.first=False
        native_time=_native_time(record)
        ref=self.source.append_derived(DERIVED['network'],{'native_time':native_time,'source_deltas':_source_deltas(record),
            'metrics':metrics,'instance_binding':'durable Sysmon gate; Network reply independently confirms PID only',
            **({'identity_recheck':identity_gate} if identity_gate is not None
               and identity_gate!=self.binding.identity_gate else {}),
            **({'network_attribution':attribution} if attribution is not None else {})},entry['source_seq'])
        self.publish(metrics,entry,native_timestamp=native_time,derived_ref=ref,identity_gate=identity_gate,
                     payload={'network_attribution':attribution} if attribution is not None else None)
    def graphics(self,packet,entry):
        if type(packet) is not dict:return
        if not any(key in packet for key in ('CoreAnimationFramesPerSecond','Device Utilization %','Renderer Utilization %','Tiler Utilization %')):return
        observation=graphics_observation(packet,entry['source_seq'],entry['observed_host_perf_ns'],entry['native_ref'],
            warmup=self.first,provenance='synthetic' if self.synthetic else 'device_capture');self.first=False
        metrics={'fps':observation['metrics']['fps']}
        metrics.update(utilization_metrics(observation['metrics'],synthetic=self.synthetic,source_version='pymobiledevice3/11.32.0'))
        ref=self.source.append_derived(DERIVED['graphics'],observation,entry['source_seq'])
        self.publish(metrics,entry,native_timestamp=observation['native_time'],derived_ref=ref)
    def finish(self):
        if self.system_cpu is not None:
            self._publish_system_settlements(self.sysmon_anchor,self.system_cpu.expire(None,
                reason=self.sysmon_end_reason))
        if self.frame:
            self.frame.flush_events();self.frame.decoder.finish()
            if self.frame.expected or self.frame.orphans:raise ValueError('Incomplete native parameter prefix')
        self.source.finish_derived()
    def close(self):
        if self.frame:self.frame.decoder.close()


class Frames:
    """Same native-window algorithm; file rotation never clears object/VM state."""
    def __init__(self,projector):
        self.projector=projector;self.source=projector.source;self.pending={};self.expected={};self.orphans={}
        self.descriptors={};self.descriptor_epochs={};self.last_end={};self.argument_matches=self.argument_mismatches=0
        self.event_buffer=[];self.event_buffer_bytes=0
        self.host_enqueue=None;self.wechat_queue_reference=None
        self.collector=native.FrameAccumulator(self.selected)
        def row(value):
            self.collector.selected(value);self.collector.records.clear();self.collector.arguments.clear();self.collector.metadata.clear()
        self.consume_primary=row
        config=self.source.archive.config
        self.decoder=ContinuousDecoder(projector.binding.target['process_id'],input_quota=config['storage']['max_data_bytes'],
            selected_quota=config['limits']['max_selected_rows'],on_row=row)
        if projector.meter is not None:
            def callback_timing(wall,cpu,start):
                projector.meter.wall.observe('app_frames.callback_with_conversion',wall,start=start)
                projector.meter.thread_cpu.observe('app_frames.callback_with_conversion',cpu,start=start)
            self.decoder.callback_timing=callback_timing
    def enable_host_enqueue(self,output,instance):
        from .host_enqueue_native import HostEnqueueDecoder
        from .host_enqueue_source import HostEnqueueSource
        primary=self.decoder
        pid=self.projector.binding.target['process_id']
        decoder=HostEnqueueDecoder(pid,input_quota=primary.input_quota,selected_quota=primary.selected_quota,
            on_row=self.consume_primary,on_enqueue=lambda row:self.host_enqueue.accept(row),
            enqueue_failed=lambda error:self.host_enqueue.fail(error))
        try:
            host_enqueue=HostEnqueueSource(output,pid,instance,run_id=self.source.archive.config['run_id'],
                synthetic=self.projector.synthetic)
        except BaseException:
            decoder.close()
            raise
        decoder.callback_timing=primary.callback_timing
        primary.close()
        self.host_enqueue=host_enqueue
        self.decoder=decoder
    def enable_wechat_queue_reference(self,roles):
        from .host_enqueue_native import HostEnqueueDecoder
        from .wechat_queue_reference import QueueSampleReference

        primary=self.decoder
        decoder=primary
        reference=QueueSampleReference(roles)
        if self.host_enqueue is None:
            decoder=HostEnqueueDecoder(self.projector.binding.target['process_id'],
                input_quota=primary.input_quota,selected_quota=primary.selected_quota,
                on_row=self.consume_primary,on_enqueue=lambda row:None,enqueue_failed=lambda error:None)
            decoder.disable_enqueue()
        try:
            decoder.enable_queue_reference(roles['host']['pid'],roles['system']['pid'],reference.accept,reference.fail)
        except BaseException:
            if decoder is not primary:decoder.close()
            raise
        if decoder is not primary:
            decoder.callback_timing=primary.callback_timing
            primary.close()
        self.decoder=decoder;self.wechat_queue_reference=reference

    def publish_queue_reference(self,points,entry):
        from .wechat_queue_reference import KEY
        for metric,window in points:
            if window is not None:
                self.source.archive.budget.count('windows',self.source.archive.config['limits']['max_windows'])
            ref=self.source.append_derived('frame-windows.jsonl',
                {'format':'perfcollectios-wechat-queue-reference-window-v1','window':window,'metric':metric},
                entry['source_seq'])
            self.projector.publish({KEY:metric},entry,native_window=window,derived_ref=ref)

    def mapping_notice(self,mapping,seq,entry=None):
        self.collector.mapping_notice(mapping,seq)
        reference=self.wechat_queue_reference
        if reference is not None:
            if mapping is not None:reference.mapping_notice(mapping,seq)
            if entry is not None:
                reference.begin_packet(b'',entry)
                self.publish_queue_reference(reference.finish_packet(),entry)
        if mapping is not None and self.host_enqueue is not None:self.host_enqueue.mapping_notice(mapping,seq)
    def finish_host_enqueue(self,primary_complete):
        return self.host_enqueue.finish(omitted=self.decoder.enqueue_omitted(),primary_complete=primary_complete)
    def feed(self,payload,entry):
        if payload.startswith(b'bplist'):
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
            values=_parse_time_mapping(payload)
            mapping=dict(zip(('mach_continuous','since1970','numerator','denominator'),values)) if values is not None else None
            self.mapping_notice(mapping,entry['source_seq'],entry)
        else:
            self.collector.ref=entry['native_ref'];start=time.perf_counter_ns()
            reference=self.wechat_queue_reference
            if self.host_enqueue is not None:self.host_enqueue.begin_packet(payload,entry)
            if reference is not None:reference.begin_packet(payload,entry)
            try:self.decoder.feed(payload,entry['source_seq'])
            finally:
                if self.host_enqueue is not None:self.host_enqueue.end_packet()
                if reference is not None:
                    if self.decoder.queue_reference_overflow(self.decoder.vm):
                        reference.error=reference.error or 'native_reference_row_budget'
                    points=reference.finish_packet()
                    if reference.error:self.decoder.disable_queue_reference()
            if reference is not None:self.publish_queue_reference(points,entry)
            if self.projector.meter is not None:
                self.projector.meter.wall.observe('app_frames.native_feed_including_callbacks',time.perf_counter_ns()-start,start=start)
                self.projector.meter.wall.observe('app_frames.native_feed_excluding_callback_body',max(0,time.perf_counter_ns()-start-self.decoder.feed_callback_ns),start=start)
    def check_argument(self,key,index,value):
        state=self.expected[key]
        if index in state['seen'] or index not in state['expected'] or state['expected'][index]!=value:
            self.argument_mismatches+=1;raise ValueError('Continuous argument raw match failed')
        state['seen'].add(index);self.argument_matches+=1
        if len(state['seen'])==len(state['expected']):self.expected.pop(key)
    def flush_events(self):
        if not self.event_buffer:return
        self.source.append_event_batch(b''.join(self.event_buffer),self.projector.current['source_seq'])
        self.event_buffer=[];self.event_buffer_bytes=0
    def selected(self,event):
        seq=self.projector.current['source_seq'];limits=self.source.archive.config['limits']
        self.source.archive.budget.count('native_event_rows',limits['max_native_event_rows'])
        role=event['role'];row=event['native']
        if self.source.archive.config.get('schema_version',1)!=2:
            start=time.perf_counter_ns();cpu=time.thread_time_ns();raw=packed(event)
            if self.projector.meter is not None:
                self.projector.meter.wall.observe('app_frames.event_serialize',time.perf_counter_ns()-start,start=start)
                self.projector.meter.thread_cpu.observe('app_frames.event_serialize',time.thread_time_ns()-cpu,start=start)
            if len(raw)>64*1024:raise ValueError('Continuous selected event byte bound')
            if self.event_buffer and (len(self.event_buffer)>=32 or self.event_buffer_bytes+len(raw)>64*1024):self.flush_events()
            self.event_buffer.append(raw);self.event_buffer_bytes+=len(raw)
        if role=='argument':
            key=stats.join_key(row);index=row['argument_index']
            if key in self.expected:self.check_argument(key,index,row['raw_value'])
            else:
                if len(self.orphans)>=512 or (key,index) in self.orphans:raise ValueError('Continuous orphan bound/duplicate')
                self.orphans[(key,index)]=row['raw_value']
            return
        identity=(row['pid'],row['path'],row['scope'].get('hex'),row['identifier_hex'],row['native_process_hash'])
        if role=='metadata':
            if row.get('format_verified'):
                fingerprint=stats.sha(stats.encode(row['raw_arguments']))
                if identity in self.descriptors and self.descriptors[identity]!=fingerprint:
                    self.descriptor_epochs[identity]=self.descriptor_epochs.get(identity,0)+1
                    for key in list(self.pending):
                        # The old End may still arrive after a new Begin.
                        if key[:5]==identity:self.pending[key]=None
                if identity not in self.descriptors and len(self.descriptors)>=64:raise ValueError('Continuous descriptor residency')
                self.descriptors[identity]=fingerprint
            return
        original=self.collector.records[-1]
        if original['decoded']['status']!='exact_core_fields':return
        key=stats.join_key(original)
        if len(self.expected)>=16:raise ValueError('Continuous parameter record residency')
        self.expected[key]={'expected':{i:stats.raw([item]) for i,item in enumerate(original['raw_scalar_items'])},'seen':set()}
        for token in list(self.orphans):
            if token[0]==key:self.check_argument(key,token[1],self.orphans.pop(token))
        group=(*identity,row['format_sha256'])
        if row['event_type']=='Begin':
            if group in self.pending:
                # Match the offline pairing rule: discard the next End for this group.
                self.pending[group]=None
            else:
                if len(self.pending)>=64:raise ValueError('Continuous active-window residency')
                self.pending[group]=original
            return
        if row['event_type']!='End' or group not in self.pending:return
        begin=self.pending.pop(group)
        if begin is None:return
        windows=stats.analyze_windows([begin,original],stats.Limits())['windows']
        for window in windows:
            self.source.archive.budget.count('windows',limits['max_windows'])
            rate=window.get('conditional_Frames_per_second_candidate');value=rate['approximation'] if rate else None
            reason='Native frame window rate' if value is not None else 'Missing native clock or pair'
            if group in self.last_end and window['native_begin']<=self.last_end[group]:value=None;reason='Native window overlap or regression'
            self.last_end[group]=window['native_end']
            if len(self.last_end)>64:raise ValueError('Continuous emitter residency')
            self.flush_events()
            ref=self.source.append_derived('frame-windows.jsonl',{'window':window,'value':value,
                'descriptor_epoch':self.descriptor_epochs.get(identity,0),'native_process_hash':row['native_process_hash']},seq)
            emitter=window['emitter_group'];key='fps.object_'+hashlib.sha256(json.dumps(emitter,sort_keys=True).encode()).hexdigest()[:12]
            metric=gauge(value,'fps','Activity.PresentedFrameStats',statistic='source_window_frame_count_rate',reason=reason)
            metric.update(render_object=emitter,semantic_status='experimental',label='FPS · PID '+str(row['pid'])+' · '+key[-6:])
            self.projector.publish({key:metric},self.projector.current,native_window=window,derived_ref=ref)
