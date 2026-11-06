"""Per-source semantics over fsynced segmented native evidence."""
import hashlib
import json
import math
import time
from .continuous_codec import decode,encode,packed,validate_native
from .continuous_native import ContinuousDecoder
from .continuous_storage import DERIVED
from . import native_activity_decoder as native,frame_presented_stats as stats,activity_frame_probe as probe
from .stream_cpu import cpu_observation,cpu_metric
from .stream_process_fields import process_observation,process_metrics
from .graphics_source import graphics_observation
from .graphics_gpu import utilization_metrics
from .network_source import _counter_state,_native_time,_source_deltas


def gauge(value,unit,source,*,scope='process',statistic='gauge',reason=None):
    valid=(type(value) in (int,float) and math.isfinite(value) and value>=0 and (unit!='bytes' or type(value) is int))
    return {'value':value if valid else None,'unit':unit,'scope':scope,'source':source,'source_version':'continuous-metrics-1',
        'statistic':statistic,'availability':'supported' if valid else 'temporarily_unavailable',
        'semantic_status':'source_defined_unverified','quality':{'status':'unverified' if valid else 'missing'},
        'reason':reason or ('Native observation; no calibration assumed' if valid else 'Native value absent or invalid')}


class Binding:
    def __init__(self,target):
        self.target=dict(target);self.native_instance=None;self.identity_gate=None;self.sysmon_observed=False;self.last_process_observed=None
    def update(self,decoded,source,seq):
        if type(decoded.get('pid')) is not int or decoded['pid']!=self.target['process_id']:raise ValueError('Sysmon PID changed')
        instance={k:decoded[k] for k in ('uniqueID','startAbsTime') if type(decoded.get(k)) is int and decoded[k]>=0}
        if self.native_instance is not None and instance!=self.native_instance:raise ValueError('Selected Sysmon instance changed or unavailable')
        if instance and self.native_instance is None:
            self.native_instance=instance
            key='uniqueID' if 'uniqueID' in instance else 'startAbsTime'
            observed={'field':key,'value':instance[key],'source':'sysmon'}
            if self.target.get('process_instance') is None:self.target={**self.target,'process_instance':observed}
            self.identity_gate=source.append_derived('target-liveness.jsonl',{'pid':decoded['pid'],
                'native_instance':instance,'process_instance':self.target.get('process_instance')},seq)
        self.sysmon_observed=True


class Projector:
    def __init__(self,source,binding,*,process_attrs=(),overhead=None,meter=None,synthetic=False,on_projection=None):
        self.source=source;self.binding=binding;self.attrs=list(process_attrs);self.overhead=overhead
        self.on_projection=on_projection;self.meter=meter;self.synthetic=synthetic;self.first=True;self.previous_network={};self.frame=None;self.current=None;self.oldest_pending=None
        self.source_unavailable=None;self.network_replies=0;self.network_empty_replies=0
        if source.source=='app_frames':self.frame=Frames(self)
    def publish(self,metrics,entry,native_window=None,native_timestamp=None,derived_ref=None):
        source=self.source;seq=entry['source_seq'];target=dict(self.binding.target)
        if source.source=='graphics':target.update(process_id=None,process_instance=None,attribution={'scope':'device_and_display','selected_app_context_only':True})
        sample={'sample_id':'unassigned','index':-1,'target':target,'observation_mode':'metric_update',
            'observation_source':source.source,'source_observation_seq':source.observations,
            'source_timestamp':{'value':entry['observed_host_perf_ns'],'unit':'ns','clock_domain':'host.perf_counter'},
            'native_window':native_window,'native_timestamp':native_timestamp,'metrics':metrics}
        sample['provenance']='synthetic_fixture' if self.synthetic else 'device_capture'
        if self.synthetic:
            sample['metrics']={key:{**value,'native_source':value['source'],'source':'synthetic_fixture',
                'semantic_status':'synthetic_only'} for key,value in metrics.items()}
        refs={'native':[entry['native_ref']],'derived':[derived_ref] if derived_ref else [entry['native_ref']]}
        if source.source=='network':refs['identity_gate']=self.binding.identity_gate
        value={'format':'ios-continuous-point-v1','run_id':source.archive.config['run_id'],'source':source.source,
            'source_seq':seq,'sample':sample,'evidence_refs':refs}
        source.append_derived('projections.jsonl',value,seq);source.observations+=1
        if self.on_projection is not None:self.on_projection()
        if self.meter:self.meter.observation(source.source,sample['source_observation_seq'],entry['observed_host_perf_ns'])
    def process(self,entry):
        self.current=entry;self.oldest_pending=entry['observed_host_perf_ns']
        if self.source.source=='app_frames':
            if entry['kind']=='data':self.frame.feed(entry['_payload'],entry)
            else:self.frame.collector.mapping_notice(probe._time_mapping_from_decoded(decode(entry['decoded_payload'])),entry['source_seq'])
            self.frame.flush_events()
        else:
            stored=json.loads(entry['_payload']);packet=decode(stored['decoded_payload'])
            if self.source.source=='sysmon':
                # New raw evidence preserves original DATA, while historical
                # tagged decoded snapshots remain readable.
                if type(packet) is bytes:
                    from .app_sync_diagnostic import _decode_packet
                    packet=_decode_packet(stored['kind'],packet)
                    validate_native(packet)
                self.sysmon(packet,entry)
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
            if self.source.source=='network':self.source.continuity.update(network_replies=self.network_replies,
                consecutive_empty_replies=self.network_empty_replies,source_unavailable=self.source_unavailable,
                first_reply_quarantine_limit=1,consecutive_empty_reply_limit=3)
    def sysmon(self,packet,entry):
        rows=packet if isinstance(packet,list) else [packet]
        if len(rows)>128:raise ValueError('Sysmon batch bound')
        for row in rows:
            if type(row) is not dict:raise ValueError('Sysmon native row type')
            if self.overhead and ('Processes' in row or 'SystemCPUUsage' in row):
                diagnostic=self.overhead.extract(row,self.attrs,observed_host_perf_ns=entry['observed_host_perf_ns'],packet_ref=entry['native_ref'])
                self.source.append_derived(DERIVED['sysmon'],{'kind':'collector_overhead','diagnostic':diagnostic},entry['source_seq'])
            if 'Processes' not in row:continue
            processes=row['Processes'];pid=self.binding.target['process_id']
            if type(processes) is not dict:raise ValueError('Sysmon Processes schema')
            if pid in processes and str(pid) in processes:raise ValueError('Ambiguous selected PID')
            values=processes.get(pid,processes.get(str(pid)))
            if values is None:raise ValueError('Selected PID exited or missing in process snapshot')
            if not isinstance(values,list) or len(values)!=len(self.attrs):raise ValueError('Sysmon process field count')
            decoded=dict(zip(self.attrs,values));self.binding.update(decoded,self.source,entry['source_seq'])
            self.binding.last_process_observed=entry['observed_host_perf_ns']
            cpu=cpu_observation(decoded,row,first_snapshot=self.first);self.first=False
            timing={'requested_interval_ms':self.source.archive.config['sources']['sysmon']['interval_ms'],'actual_sampling':'observed separately'}
            metrics={'cpu.process_percent_of_core':cpu_metric(cpu,synthetic=self.synthetic,source_version='pymobiledevice3/11.32.0',timing=timing),
                'memory.phys_footprint_bytes':gauge(decoded.get('physFootprint'),'bytes','pymobiledevice3.sysmontap.physFootprint')}
            metrics.update(process_metrics(process_observation(decoded,cpu['native_window']),include_memory=True,include_io=True,
                synthetic=self.synthetic,source_version='pymobiledevice3/11.32.0',timing=timing))
            ref=self.source.append_derived(DERIVED['sysmon'],{'decoded_process':encode(decoded),'CPU':cpu,'native_window':cpu['native_window']},entry['source_seq'])
            self.publish(metrics,entry,cpu['native_window'],derived_ref=ref)
    def network(self,packet,entry):
        if not self.binding.identity_gate or not self.binding.native_instance:raise ValueError('Network identity gate unavailable')
        pid=self.binding.target['process_id']
        self.network_replies+=1
        def diagnostic(reason,returned_pid=None,*,unavailable=False):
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
        record=packet[pid];metrics={}
        for field,key in [('net.rx.bytes','network.process_rx_bytes'),('net.tx.bytes','network.process_tx_bytes')]:
            value,availability,quality,reason=_counter_state(record,field)
            reset=value is not None and field in self.previous_network and value<self.previous_network[field]
            metrics[key]=gauge(None if self.first else value,'bytes','pymobiledevice3.network_statistics.'+field,
                statistic='cumulative_counter',reason='First reply belongs to an earlier sampling window' if self.first else
                'Native cumulative counter regressed; no rate calculated' if reset else reason)
            metrics[key]['counter_continuity']='reset' if reset else 'initial' if field not in self.previous_network else 'continuous'
            if value is not None:self.previous_network[field]=value
        self.first=False
        native_time=_native_time(record)
        ref=self.source.append_derived(DERIVED['network'],{'native_time':native_time,'source_deltas':_source_deltas(record),
            'metrics':metrics,'instance_binding':'durable Sysmon gate; Network reply independently confirms PID only'},entry['source_seq'])
        self.publish(metrics,entry,native_timestamp=native_time,derived_ref=ref)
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
        self.collector=native.FrameAccumulator(self.selected)
        def row(value):
            self.collector.selected(value);self.collector.records.clear();self.collector.arguments.clear();self.collector.metadata.clear()
        config=self.source.archive.config
        self.decoder=ContinuousDecoder(projector.binding.target['process_id'],input_quota=config['storage']['max_data_bytes'],
            selected_quota=config['limits']['max_selected_rows'],on_row=row)
        if projector.meter is not None:
            def callback_timing(wall,cpu,start):
                projector.meter.wall.observe('app_frames.callback_with_conversion',wall,start=start)
                projector.meter.thread_cpu.observe('app_frames.callback_with_conversion',cpu,start=start)
            self.decoder.callback_timing=callback_timing
    def feed(self,payload,entry):
        if payload.startswith(b'bplist'):
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
            values=_parse_time_mapping(payload)
            if values is not None:self.collector.mapping_notice(dict(zip(('mach_continuous','since1970','numerator','denominator'),values)),entry['source_seq'])
        else:
            self.collector.ref=entry['native_ref'];start=time.perf_counter_ns()
            self.decoder.feed(payload,entry['source_seq'])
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
        start=time.perf_counter_ns();cpu=time.thread_time_ns();raw=packed(event)
        if self.projector.meter is not None:
            self.projector.meter.wall.observe('app_frames.event_serialize',time.perf_counter_ns()-start,start=start)
            self.projector.meter.thread_cpu.observe('app_frames.event_serialize',time.thread_time_ns()-cpu,start=start)
        if len(raw)>64*1024:raise ValueError('Continuous selected event byte bound')
        if self.event_buffer and (len(self.event_buffer)>=32 or self.event_buffer_bytes+len(raw)>64*1024):self.flush_events()
        self.event_buffer.append(raw);self.event_buffer_bytes+=len(raw);role=event['role'];row=event['native']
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
                        if key[:5]==identity:self.pending.pop(key)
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
            if group not in self.pending and len(self.pending)>=64:raise ValueError('Continuous active-window residency')
            self.pending[group]=original;return
        if row['event_type']!='End' or group not in self.pending:return
        begin=self.pending.pop(group)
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
