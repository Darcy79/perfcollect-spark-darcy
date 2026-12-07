"""Explicit continuous multi-source capture on the caller-owned SDK/DVT."""
import asyncio
from collections import deque
import os
import time
import types
import importlib
from dataclasses import dataclass, replace
from pathlib import Path

from . import activity_frame_probe as probe
from .activity_read_owner import ActivityReadOwner,WAITING
from .activity_stages import StageWorker
from .capture_overhead import PipelineOverhead,SysmonOverhead
from .continuous_contract import COREPROFILE_FRAME_SOURCE,MANUAL_END_CONDITION,MANUAL_READY_FORMAT,validate_request
from .continuous_codec import encode
from .continuous_storage import Archive,DeliveryArchive,SOURCES
from .continuous_projection import Projector,Binding
from .continuous_sources import TapSource,ServiceSource
from .frame_trace_source import _StopRequested

_TARGET_REVALIDATION_INTERVAL_S = 5
_TARGET_REVALIDATION_TIMEOUT_S = 2


def configure_wire(sdk,config,*,connection=None,coreprofile=False):
    from .capacity import BOUNDED_CAPACITY
    from .dtx_budget import configure_dtx_capacity,CONTINUOUS_ASSEMBLY_BYTES
    state=sdk.budget;state.enable_stream();limits=config['limits'];original=state.snapshot
    state.select_transport_profile('continuous_metrics_v1',coreprofile=coreprofile)
    if getattr(state,'continuous_metrics_used',False):raise ValueError('Continuous capture requires a fresh worker SDK budget')
    state.continuous_metrics_used=True
    if connection is not None:state.bind_connection(connection)
    # Reuse reviewed per-message/resident shape bounds, not any short-session
    # duration, archive, observation or cumulative wire limits.
    state.capacity=replace(BOUNDED_CAPACITY,assembly=CONTINUOUS_ASSEMBLY_BYTES)
    bindings=types.SimpleNamespace(**{key:importlib.import_module('pymobiledevice3.dtx.'+module)
        for key,module in [('reader','_reader'),('fragmenter','fragmenter'),('structs','structs')]})
    configure_dtx_capacity(bindings,state)
    def charge(self,size,*,progress=True):
        self.fragments+=1;self.wire_bytes+=size
        if progress:
            self.progress_wire_bytes+=size;self.progress_fragments+=1
        self.check_wire_limits(limits['max_wire_bytes'],limits['max_wire_fragments'])
    def snapshot():
        result=original();result['stream_budget'].update(profile='continuous_metrics_v1',
            session_wire_limit=limits['max_wire_bytes'],session_fragment_limit=limits['max_wire_fragments'])
        return result
    state.charge=types.MethodType(charge,state);state.snapshot=snapshot


class _CompactFreshnessWatch:
    """A queued point needs ACK progress even when its observation is recent."""
    def __init__(self, policy):
        self.byte_limit = policy['max_backlog_data_bytes']
        self.grace_ns = policy['violation_grace_s'] * 1e9
        self.ack_limit_ns = min(policy['max_oldest_pending_age_s'], policy['max_observation_to_ack_s']) * 1e9
        self.last_ack_seq = -1
        self.ack_wait_since = None
        self.byte_violation_since = None

    def check(self, now, *, published, ack_seq, backlog):
        if backlog > self.byte_limit:
            if self.byte_violation_since is None:
                self.byte_violation_since = now
            elif now - self.byte_violation_since >= self.grace_ns:
                return 'backlog_bytes'
        else:
            self.byte_violation_since = None

        if published <= ack_seq + 1:
            self.ack_wait_since = None
        elif self.ack_wait_since is None or ack_seq > self.last_ack_seq:
            self.ack_wait_since = now
        self.last_ack_seq = ack_seq
        if self.ack_wait_since is not None and now - self.ack_wait_since >= self.ack_limit_ns + self.grace_ns:
            return 'ack_stall'
        return None


@dataclass(frozen=True)
class _SourceTasks:
    receive: asyncio.Task
    derive: asyncio.Task


async def run_continuous_metrics_owned(dvt,sdk,config,*,emit,validate_target,stop_event=None,
                                      on_ready=None,_adapters=None,overhead_bindings=(),diagnostics_lockdown=None,
                                      network_confirmation=None):
    """Source owners remain alive through stop-tail drain. emit ACKs one point.

    Public worker owns the deadline/reap and DVT/RSD/USB teardown. An opt-in
    child owns its paired USB or RemotePairing provider for battery diagnostics. Synthetic adapters need
    config.synthetic=True; the SDK fixture itself may still use real channels.
    """
    capture_entry=time.perf_counter_ns()
    probe.validate_capture(config, owned=True)
    temperature_enabled=config.get('temperature_enabled',False)
    if type(temperature_enabled) is not bool:raise ValueError('temperature_enabled must be boolean')
    temperature_options={}
    if 'temperature_interval_s' in config:
        from .temperature_sidecar import validate_interval
        temperature_options['interval_s']=validate_interval(config['temperature_interval_s'])
    network_state_enabled=config.get('network_state_enabled',False)
    if type(network_state_enabled) is not bool:raise ValueError('network_state_enabled must be boolean')
    host_enqueue_enabled=config.get('host_enqueue_enabled',False)
    if type(host_enqueue_enabled) is not bool:raise ValueError('host_enqueue_enabled must be boolean')
    queue_reference_enabled=config.get('wechat_host_queue_sample_enabled',False)
    if type(queue_reference_enabled) is not bool:raise ValueError('wechat_host_queue_sample_enabled must be boolean')
    coreprofile_enabled=config.get('coreprofile_graphics_enabled',False)
    if type(coreprofile_enabled) is not bool:raise ValueError('coreprofile_graphics_enabled must be boolean')
    request=validate_request({key:config[key] for key in ('profile','continuous')});policy=request['continuous']
    if coreprofile_enabled!=(policy.get('frame_source')==COREPROFILE_FRAME_SOURCE):
        raise ValueError('CoreProfile capture flag differs from the continuous frame source')
    if coreprofile_enabled:host_enqueue_enabled=queue_reference_enabled=False
    early_coreprofile=coreprofile_enabled and config['transport']['kind']=='remote_pairing'
    startup_controls_done=asyncio.Event() if early_coreprofile else None
    manual=policy.get('end_condition')==MANUAL_END_CONDITION
    if manual and (not callable(getattr(stop_event,'is_set',None)) or not callable(on_ready)):
        raise ValueError('Manual capture requires an owned stop event and a ready callback')
    startup_origin=config.get('_startup_started_host_perf_ns',capture_entry)
    if type(startup_origin) is not int:raise ValueError('Internal startup origin must be host perf nanoseconds')
    startup_timing={'owned_selection_entry_host_perf_ns':startup_origin,
        'target_accepted_host_perf_ns':config.get('_target_accepted_host_perf_ns'),
        'capture_entry_host_perf_ns':capture_entry,'source_ready_host_perf_ns':{},
        'source_start_began_host_perf_ns':{},'source_tap_started_host_perf_ns':{}}
    def startup_remaining():
        return (startup_origin+policy['startup_timeout_s']*1_000_000_000-time.perf_counter_ns())/1e9
    if _adapters is not None and config.get('synthetic') is not True:raise ValueError('Injected adapters require synthetic=True')
    target=config.get('target') or {'device_id':config['transport'].get('serial','owned-rsd'),
        'app_id':config['app_id'],'process_id':config['pid'],'target_generation':0,'process_instance':None}
    if type(target) is not dict or target['process_id']!=config['pid'] or target['app_id']!=config['app_id']:raise ValueError('Continuous selected target differs')
    if getattr(dvt,'_perfcollect_app_sync_active',False):raise ValueError('Owned DVT is already in use')
    connection=dvt.dtx
    if getattr(connection,'_continuous_metrics_used',False):raise ValueError('Continuous capture requires a fresh owned DVT')
    connection._continuous_metrics_used=True
    probe.verify_sdk_contract()
    from .sdk_contract import verify_sources
    verify_sources(manifest_name='sdk_contract_graphics_11_32_0.json')
    verify_sources(manifest_name='sdk_contract_network_11_32_0.json')
    configure_wire(sdk,policy,connection=connection,coreprofile=coreprofile_enabled);meter=PipelineOverhead();stop=asyncio.Event();raw_done=asyncio.Event();derived_done=asyncio.Event()
    source_stop={source:asyncio.Event() for source in SOURCES}
    workers={name:StageWorker(name,meter.wall) for name in ['setup','delivery','metadata']+
        [source+'.raw' for source in SOURCES]+[source+'.derive' for source in SOURCES]}
    archive_type=Archive
    lean=policy['schema_version']==2
    if lean:
        from .continuous_lean import LeanArchive
        archive_type=LeanArchive
    try:
        async with asyncio.timeout(max(0,startup_remaining())):archive=await workers['setup'].run(archive_type,config['output'],request)
    except BaseException:
        for worker in workers.values():worker.close()
        raise
    if coreprofile_enabled:
        from .dtx_budget import CONTINUOUS_COREPROFILE_MESSAGE_BYTES
        archive.sources['app_frames'].app_frames_data_limit=CONTINUOUS_COREPROFILE_MESSAGE_BYTES
    startup_timing['archive_ready_host_perf_ns']=time.perf_counter_ns()
    loop=asyncio.get_running_loop();source_ready={s:asyncio.Event() for s in SOURCES};projection_ready=asyncio.Event()
    archive.budget.wall_timings=meter.wall;archive.budget.cpu_timings=meter.thread_cpu
    fresh=policy['freshness']
    network_recheck_s=0
    if config['app_id']=='com.tencent.xin' and policy['sources']['network']['enabled']:
        # Keep time for real projection/ACK after the optional identity wait.
        network_recheck_s=min(2.25, fresh['max_oldest_pending_age_s']/2, fresh['max_observation_to_ack_s']/2)
    binding=Binding(target,network_recheck_s=network_recheck_s)
    delivery=DeliveryArchive(archive,emit);projectors={};owners={};adapters={}
    source_tasks={}
    compact_sysmon_attrs=(lean and delivery.reference_delivery
                          and os.environ.get('PERFCOLLECT_IOS_SYSMON_PROC_ATTRS','compact')=='compact')
    formal_compact=manual and lean and policy.get('stop_policy')=='manual' and delivery.reference_delivery
    compact_watch=_CompactFreshnessWatch(policy['freshness']) if formal_compact else None
    statuses={s:{'required':policy['sources'][s]['required'] and not (coreprofile_enabled and s=='app_frames'),
        'enabled':policy['sources'][s]['enabled'],
        'status':'not_started'} for s in SOURCES}
    source_received={s:0 for s in SOURCES}
    data_flow={s:{'enqueue_bytes':0,'consume_bytes':0,'max_queue_age_ns':0,
                  'handoff_high_water':0,'buckets':deque(maxlen=24)} for s in SOURCES}
    flow_origin=time.perf_counter_ns()
    last_read={s:None for s in SOURCES};raw_pending={s:None for s in SOURCES}
    first_error=None;started=time.perf_counter_ns();source_started=None
    freshness={'warned':False,'maximum_oldest_pending_age_s':0,'backlog_data_bytes_peak':0,'public_render_latency':'not_measured_by_worker'}
    receipt={'format':'ios-continuous-receipt-v2' if lean else 'ios-continuous-receipt-v1','run_id':policy['run_id'],'profile':request['profile'],
        'status':'failed','stop_reason':None,'error':None,'outer_owner_audit':{'status':'pending'}}
    if config['app_id'] == 'com.tencent.xin' and policy['sources']['network']['enabled']:
        from .wechat_network import main_process_scope
        receipt['wechat_network_attribution'] = (config.get('_wechat_network_attribution')
                                                 or main_process_scope(config['pid']))
    if lean:
        receipt.update(schema_version=2,raw_retention={'capacity_bytes':policy['raw_retention_bytes'],'raw_history_complete':False,
            'index_file':'raw-window-index.json','raw_file':'raw-window.bin'})
    revalidation={'query_timeouts':0, 'first_query_timeout':None, 'last_query_timeout':None}
    if formal_compact:
        receipt['target_revalidation']=revalidation
        freshness['age_limit_exceeded']=False
    if manual:
        receipt['end_condition']=MANUAL_END_CONDITION
        if 'stop_policy' in policy:receipt['stop_policy']=policy['stop_policy']
    if coreprofile_enabled:
        from .coreprofile_graphics import (INGRESS_GAP, SOURCE as coreprofile_source,SCOPE as coreprofile_scope,
            STATUS_FORMAT as coreprofile_status_format,IDLE_NS as coreprofile_idle_ns,CoreProfileProjector)
        receipt['coreprofile_graphics']={'status':'not_started','source':coreprofile_source,'scope':coreprofile_scope,
            'remote_tail':'unknown','emitted_windows':0,'missing_points':0}
    startup_done=False
    if hasattr(validate_target,'set_stage_worker'):validate_target.set_stage_worker(workers['metadata'],meter.wall)

    def fail(exc,stage,*,default_reason=''):
        nonlocal first_error
        observed=getattr(exc,'_probe_observed_perf_ns',time.perf_counter_ns())
        reason=str(exc) or default_reason
        error={'type':type(exc).__name__,'reason':reason[:512],'stage':stage,'observed_host_perf_ns':observed}
        if first_error is None or observed<first_error['observed_host_perf_ns']:first_error=error
        category='storage_budget_exhausted' if reason.startswith('storage_budget_exhausted') else 'storage_low_space' if reason.startswith('storage_low_space') else 'source_error'
        if manual:
            gate=(getattr(exc,'evidence',None) or {}).get('gate')
            if reason.startswith('session count quota:') or gate in ('dtx_session_wire_bytes','dtx_session_fragments'):
                category='capture_limit_reached'
        receipt['stop_reason']=receipt['stop_reason'] or category;stop.set()

    def coreprofile_unavailable(reason):
        statuses['app_frames']['availability']='unavailable'
        statuses['app_frames'].setdefault('reason',reason)
        source_stop['app_frames'].set()

    def archive_item(source,kind,payload,observed):
        if lean:
            entry=archive.sources[source].append_native(kind,payload,observed)
            with meter.span(source,'derive',entry['source_seq']):projectors[source].process(entry)
            return entry
        with meter.span(source,'serialize'):
            native_payload=payload
            # DATA is already the bounded original SDK archive. Retain it
            # losslessly; do not unarchive all processes only to re-encode
            # them and reverse that conversion again in the derive stage.
            if source=='sysmon' and kind not in ('data','plist'):raise ValueError('Unknown Sysmon message kind')
            if source=='sysmon' and kind=='data' and type(payload) is not bytes:raise ValueError('Sysmon DATA must be original bytes')
            snapshot=None if source=='app_frames' and kind=='data' else encode(native_payload)
        with meter.span(source,'raw_fsync'):
            return archive.sources[source].append_native(kind,payload,observed,encoded_payload=snapshot)

    async def record_coreprofile_status(reason,*,terminal=False):
        source='app_frames';observed=time.perf_counter_ns()
        source_received[source]+=1;last_read[source]=raw_pending[source]=observed
        payload={'format':coreprofile_status_format,'reason':reason,'terminal':terminal}
        await workers[source+'.raw'].run(archive_item,source,'plist',payload,observed,
            seq=archive.sources[source].confirmed_seq+1)
        raw_pending[source]=None;source_ready[source].set();progress(source)

    def progress(source):
        state=archive.sources[source]
        if last_read[source] is None:return
        pending=raw_pending[source]
        projected=projectors.get(source)
        if projected is not None and projected.oldest_pending is not None:pending=min(pending,projected.oldest_pending) if pending is not None else projected.oldest_pending
        meter.progress(source,received=source_received[source],archived=state.confirmed_seq,derived=state.derived_seq,
            received_bytes=state.total_native_bytes,archived_bytes=state.total_native_bytes,derived_bytes=state.derived_native_bytes,
            observed_host_perf_ns=last_read[source],oldest_pending_age_ns=max(0,time.perf_counter_ns()-pending) if pending is not None else 0)

    def account_data(counters,key,size,stamp):
        counters[key]+=size
        second=max(0,stamp-flow_origin)//1_000_000_000
        buckets=counters['buckets']
        if buckets and second<buckets[-1]['second']:
            # A prefetched status packet can commit after the preceding DATA
            # packet's consume bucket. Keep the observation bucket chronological.
            for bucket in reversed(buckets):
                if bucket['second']==second:
                    bucket[key]+=size
                    return
            if len(buckets)==buckets.maxlen and second<buckets[0]['second']:return
            entry={'second':second,'enqueue_bytes':0,'consume_bytes':0}
            entry[key]=size
            ordered=sorted((*buckets,entry),key=lambda row:row['second'])
            buckets.clear();buckets.extend(ordered)
            return
        if not buckets or buckets[-1]['second']!=second:
            buckets.append({'second':second,'enqueue_bytes':0,'consume_bytes':0})
        buckets[-1][key]+=size

    async def receiver(source,adapter):
        coreprofile=coreprofile_enabled and source=='app_frames'
        overlap=coreprofile and lean
        async def read():
            item=await adapter.read()
            kind,payload=item[:2];observed=item[2] if len(item)==3 else time.perf_counter_ns()
            source_received[source]+=1;last_read[source]=observed
            counters=data_flow[source]
            held=2 if owner.ahead is asyncio.current_task() else 1
            counters['handoff_high_water']=max(counters['handoff_high_water'],held)
            if overlap and kind=='data':account_data(counters,'enqueue_bytes',len(payload),observed)
            return kind,payload,observed
        owner=ActivityReadOwner(read,budget=sdk.budget);owners[source]=owner
        closing=None
        idle_reported_at=None
        sysmon_fault_reported=False

        async def close_owned():
            if startup_controls_done is not None:
                await startup_controls_done.wait()
            async with asyncio.timeout(policy['stop_grace_s']):
                await adapter.stop_receiving()

        async def check_coreprofile_idle():
            nonlocal idle_reported_at
            if closing is not None or stop.is_set() or source_stop[source].is_set():return
            if owner.pending and owner.task.done():return
            projector=projectors[source];state=archive.sources[source]
            if state.confirmed_seq==0:
                await record_coreprofile_status('awaiting_complete_native_window')
            elif state.derived_seq==state.confirmed_seq:
                observed=(projector.last_event_host_ns or startup_timing.get('coreprofile_resubscribed_host_perf_ns')
                          or startup_timing['source_ready_host_perf_ns'][source])
                if observed!=idle_reported_at and time.perf_counter_ns()-observed>=coreprofile_idle_ns:
                    await record_coreprofile_status('no_recent_graphics_events')
                    idle_reported_at=observed
        try:
            while True:
                if (stop.is_set() or source_stop[source].is_set()) and closing is None:
                    closing=asyncio.create_task(close_owned())
                if closing is not None and closing.done() and not owner.pending and not adapter.pending():
                    await closing;break
                item=await owner.poll(.02 if closing else .1,monitor_budget=closing is None)
                if item is WAITING:
                    if lean and source=='sysmon' and projectors[source].sysmon_expiry_delay()==0:
                        await workers[source+'.raw'].run(projectors[source].expire_system_cpu)
                    if coreprofile:await check_coreprofile_idle()
                    if closing is not None and closing.done() and not owner.pending and not adapter.pending():await closing;break
                    continue
                kind,payload,observed=item
                raw_pending[source]=observed
                state=archive.sources[source]
                before=state.total_native_bytes
                if (overlap and kind=='data' and closing is None and not stop.is_set()
                        and not source_stop[source].is_set() and not (stop_event and stop_event.is_set())):
                    owner.start_read_ahead()
                try:await workers[source+'.raw'].run(archive_item,source,kind,payload,observed,seq=state.confirmed_seq+1)
                except BaseException as exc:owner.reject_delivery(exc);raise
                owner.commit();raw_pending[source]=None;source_ready[source].set();progress(source)
                if lean and source=='sysmon' and not sysmon_fault_reported and projectors[source].sysmon_failure is not None:
                    sysmon_fault_reported=True
                    fail(projectors[source].sysmon_failure,'sysmon.projection')
                finished=time.perf_counter_ns()
                counters=data_flow[source]
                size=state.total_native_bytes-before
                if not (overlap and kind=='data'):account_data(counters,'enqueue_bytes',size,observed)
                account_data(counters,'consume_bytes',size,finished)
                counters['max_queue_age_ns']=max(counters['max_queue_age_ns'],finished-observed)
                if not coreprofile:sdk.budget.mark_durable_progress()
                if coreprofile:
                    if lean and projectors[source].source_unavailable:
                        projector=projectors[source]
                        reason=projector.source_unavailable['reason']
                        if reason==INGRESS_GAP and startup_controls_done is not None:
                            # Re-subscription opens a new control channel.
                            await startup_controls_done.wait()
                        if (reason==INGRESS_GAP and closing is None and not stop.is_set()
                                and not (stop_event and stop_event.is_set())
                                and callable(getattr(adapter,'reopen_after_gap',None))
                                and await adapter.reopen_after_gap(
                                    lambda: stop.is_set() or bool(stop_event and stop_event.is_set()))):
                            await workers[source+'.raw'].run(projector.resume_after_gap)
                            startup_timing['coreprofile_resubscribed_host_perf_ns']=time.perf_counter_ns()
                        else:
                            coreprofile_unavailable(reason)
                    await check_coreprofile_idle()
        except Exception as exc:
            normal_end=closing is not None and (isinstance(exc,EOFError) or type(exc).__name__ in ('QueueShutDown','QueueShutDownError'))
            if not normal_end:
                if source=='sysmon':
                    projectors[source].sysmon_end_reason='Sysmon stream failed before system CPU pairing completed'
                if (coreprofile_enabled and source=='app_frames' and raw_pending[source] is None
                        and not sdk.budget.failed.is_set()):
                    reason=getattr(exc,'code',None) or type(exc).__name__
                    coreprofile_unavailable(reason)
                    try:await record_coreprofile_status(reason,terminal=True)
                    except Exception as archive_error:fail(archive_error,source+'.source_status')
                else:fail(exc,source+'.receive')
        finally:
            if closing is None:
                closing=asyncio.create_task(close_owned())
            try:await closing
            except Exception as exc:
                if coreprofile_enabled and source=='app_frames' and not sdk.budget.failed.is_set():
                    coreprofile_unavailable('coreprofile_stop_failed')
                else:fail(exc,source+'.close')
            statuses[source]['read_handoff']=await owner.close()
            if not workers[source+'.raw'].unsettled:
                def finish_raw():
                    session=getattr(adapter,'session',None)
                    if session is not None:
                        status={'kind':'source_stop_diagnostic','source':source,
                            'observed_host_perf_ns':time.perf_counter_ns(),
                            'session_stop_reason':receipt.get('stop_reason'),
                            'session_first_error':dict(first_error) if first_error is not None else None,
                            'stop_integrity':session.stop_integrity,'source_error':session.source_error,
                            'stop_trace':list(session.stop_trace)}
                        state=archive.sources[source]
                        if state.segment>=0:
                            state._file('source-status.jsonl').append(archive.pack(status))
                    archive.sources[source].finish_raw()
                try:await workers[source+'.raw'].run(finish_raw)
                except Exception as exc:fail(exc,source+'.raw_seal')
            statuses[source]['status']='stopped' if first_error is None else 'ended_with_session_error'
            source_ready[source].set()

    async def derive(source,projector):
        state=archive.sources[source]
        sysmon_fault_reported=False
        try:
            if lean:
                while not state.raw_done and not raw_done.is_set():
                    source_ready[source].clear()
                    if not state.raw_done and not raw_done.is_set():await source_ready[source].wait()
                if state.raw_done:await workers[source+'.raw'].run(projector.finish)
                return
            while not state.raw_done or state.derived_seq<state.confirmed_seq:
                if state.derived_seq<state.confirmed_seq:
                    def work():
                        entry=state.read_next()
                        if entry is not None:
                            with meter.span(source,'derive',entry['source_seq']):projector.process(entry)
                        return projector.source_unavailable
                    unavailable=await workers[source+'.derive'].run(work)
                    if source=='sysmon' and not sysmon_fault_reported and projector.sysmon_failure is not None:
                        sysmon_fault_reported=True
                        fail(projector.sysmon_failure,'sysmon.projection')
                    if unavailable is not None and source=='app_frames' and coreprofile_enabled:
                        coreprofile_unavailable(unavailable['reason'])
                    elif unavailable is not None:
                        if source!='network' or policy['sources'][source]['required']:
                            raise ValueError('Required network source unavailable: '+unavailable['reason'])
                        if not source_stop[source].is_set():
                            # Lifecycle remains stopped after drain, so public
                            # termination/ACK checks still apply to this source.
                            statuses[source].update(availability='unavailable',reason=unavailable['reason'],source_unavailable=unavailable)
                            source_stop[source].set()
                    progress(source)
                else:
                    if raw_done.is_set():return
                    source_ready[source].clear()
                    # Publish watermark before signaling. Recheck after clear
                    # so a coalesced cross-thread completion cannot be lost.
                    if state.raw_done or state.derived_seq<state.confirmed_seq or raw_done.is_set():continue
                    delay=projector.sysmon_expiry_delay() if source=='sysmon' else None
                    if delay is None:
                        await source_ready[source].wait()
                    else:
                        try:await asyncio.wait_for(source_ready[source].wait(),delay)
                        except TimeoutError:await workers[source+'.derive'].run(projector.expire_system_cpu)
            await workers[source+'.derive'].run(projector.finish)
        except Exception as exc:fail(exc,source+'.derive')

    async def deliver():
        try:
            while not derived_done.is_set() or delivery.ACKs<sum(s.observations for s in archive.sources.values()):
                projection_ready.clear()
                with meter.wall.span('delivery.await_job'):
                    point=await workers['delivery'].run(delivery.deliver_next)
                if point is None:
                    if derived_done.is_set() and delivery.ACKs>=sum(s.observations for s in archive.sources.values()):break
                    await projection_ready.wait()
            await workers['delivery'].run(delivery.seal)
        except Exception as exc:fail(exc,'delivery')

    async def validate_loop():
        initial=checked
        while not stop.is_set():
            try:await asyncio.wait_for(stop.wait(),_TARGET_REVALIDATION_INTERVAL_S)
            except TimeoutError:
                now=time.perf_counter_ns()
                selected_fresh=(binding.native_instance is not None and binding.last_process_observed is not None
                                and now-binding.last_process_observed<_TARGET_REVALIDATION_INTERVAL_S*1e9)
                app_frames=projectors.get('app_frames')
                reference=app_frames.frame.wechat_queue_reference if app_frames is not None and app_frames.frame is not None else None
                refresh=reference is not None and reference.error is None and now-reference.verified_ns>=8_000_000_000
                if selected_fresh and not refresh:continue
                for _ in range(2 if formal_compact else 1):
                    # A cancelled metadata decode can still own its executor slot.
                    if formal_compact and workers['metadata'].unsettled:break
                    try:
                        current=await asyncio.wait_for(validate_target(),_TARGET_REVALIDATION_TIMEOUT_S)
                    except TimeoutError as exc:
                        if formal_compact:
                            detail={'type':type(exc).__name__, 'stage':'target_revalidation.query',
                                    'reason':str(exc)[:512] or
                                        f'Selected process revalidation exceeded {_TARGET_REVALIDATION_TIMEOUT_S:g} s',
                                    'observed_host_perf_ns':getattr(exc,'_probe_observed_perf_ns',time.perf_counter_ns())}
                            revalidation['query_timeouts']+=1
                            if revalidation['first_query_timeout'] is None:
                                revalidation['first_query_timeout']=detail
                            revalidation['last_query_timeout']=detail
                            if sdk.budget.failed.is_set():
                                fail(exc,detail['stage'],default_reason=detail['reason']);return
                            if stop.is_set() or stop_event.is_set():return
                        if selected_fresh and refresh:
                            reference.refresh_roles(None)
                            break
                        if formal_compact:
                            # The elected Sysmon row must still advance within its
                            # existing deadline. A missing RPC reply proves no change.
                            continue
                        raise
                    except Exception as exc:
                        if not formal_compact:raise
                        fail(exc,'target_revalidation.query');return
                    if current.get('pid')!=config['pid'] or current.get('instance_key')!=initial.get('instance_key'):
                        exc=ValueError('Selected process identity changed')
                        if not formal_compact:raise exc
                        fail(exc,'target_revalidation.identity');return
                    if reference is not None:reference.refresh_roles(current.get('wechat_queue_roles'))
                    break

    async def watch():
        expected=time.perf_counter_ns()+20_000_000;violation=None
        while not derived_done.is_set():
            await asyncio.sleep(.02);now=time.perf_counter_ns();meter.wall.observe('event_loop.lag',max(0,now-expected));expected=now+20_000_000
            if binding.sysmon_missing_since is not None and now-binding.sysmon_missing_since>=5_000_000_000:
                fail(ValueError('Selected PID Sysmon missing duration exceeded'),'sysmon.missing');return
            if manual and not stop.is_set() and not stop_event.is_set():
                last=max(manual_ready,binding.last_process_observed or 0)
                if now-last>=policy['progress_timeout_s']*1_000_000_000:
                    receipt['stop_reason']='required_source_idle'
                    fail(TimeoutError('Selected Sysmon observations stopped progressing'),'sysmon.progress');return
            watched=[name for name in SOURCES if not (coreprofile_enabled and name=='app_frames')]
            pending=[projectors[name].oldest_pending for name in watched
                     if name in projectors and projectors[name].oldest_pending is not None]
            pending.extend(raw_pending[name] for name in watched if raw_pending[name] is not None)
            if delivery.pending_observed is not None:pending.append(delivery.pending_observed)
            age=(now-min(pending))/1e9 if pending else 0
            backlog=sum(archive.sources[name].total_native_bytes-archive.sources[name].derived_native_bytes
                        for name in watched)
            fresh=policy['freshness']
            freshness['maximum_oldest_pending_age_s']=max(freshness['maximum_oldest_pending_age_s'],age)
            freshness['backlog_data_bytes_peak']=max(freshness['backlog_data_bytes_peak'],backlog)
            if age>fresh['warn_observation_to_ack_s']:freshness['warned']=True
            age_exceeded=age>min(fresh['max_oldest_pending_age_s'],fresh['max_observation_to_ack_s'])
            if compact_watch is not None:
                if age_exceeded:freshness['age_limit_exceeded']=True
                published=sum(state.observations for state in archive.sources.values())
                failure=compact_watch.check(now,published=published,ack_seq=delivery.ACKs-1,backlog=backlog)
                if failure is not None:
                    freshness['failure']=failure
                    if first_error is None:
                        receipt['stop_reason']='freshness_budget_exceeded'
                        fail(ValueError('freshness_budget_exceeded'),'freshness')
                    return
                continue
            bad=age_exceeded or backlog>fresh['max_backlog_data_bytes']
            if bad:
                if violation is None:violation=now
                elif (now-violation)/1e9>=fresh['violation_grace_s']:
                    receipt['stop_reason']='freshness_budget_exceeded';fail(ValueError('freshness_budget_exceeded'),'freshness');return
            else:violation=None

    def backpressure_snapshot(source):
        state=archive.sources[source]
        projector=projectors.get(source)
        return {'source':source,'observed_host_perf_ns':time.perf_counter_ns(),
            'received':source_received[source],'archived':state.confirmed_seq,'derived':state.derived_seq,
            'ACKs':delivery.ACKs,'raw_pending_host_perf_ns':raw_pending[source],
            'derive_pending_host_perf_ns':projector.oldest_pending if projector is not None else None,
            'raw_job_active':workers[source+'.raw'].unsettled,
            'derive_job_active':workers[source+'.derive'].unsettled,
            'delivery_job_active':workers['delivery'].unsettled,
            'active_stage_workers':[name for name,worker in workers.items() if worker.unsettled],
            'segment_id':state.segment,'segment_messages':state.message_count,
            'recent_slow_spans':meter.wall.snapshot()['recent_slow_spans']}

    def start_source_tasks(source, adapter, projector):
        source_tasks[source] = _SourceTasks(
            receive=asyncio.create_task(receiver(source, adapter)),
            derive=asyncio.create_task(derive(source, projector)),
        )

    async def start_coreprofile():
        from .coreprofile_graphics import CoreProfileSource
        source='app_frames'
        adapter=projector=None
        channels_before=set(connection._channels) if early_coreprofile else None
        try:
            # Keep an optional handshake inside its own startup budget.
            async with asyncio.timeout(min(10.0,max(0,startup_remaining()-.75))):
                adapter=(_adapters or {}).get(source)
                if adapter is None:adapter=CoreProfileSource(dvt,getattr(validate_target,'info',None))
                adapters[source]=adapter
                startup_timing['source_start_began_host_perf_ns'][source]=time.perf_counter_ns()
                await adapter.start()
                startup_timing['source_tap_started_host_perf_ns'][source]=time.perf_counter_ns()
                state=archive.sources[source]
                state.schema=adapter.schema
                projector=CoreProfileProjector(state,binding,adapter.timebase,meter=meter,
                    publication_allowed=(lambda: delivery.ACKs_by_source['sysmon']>0) if early_coreprofile else None,
                    synthetic=config.get('synthetic') is True,on_projection=lambda:loop.call_soon_threadsafe(projection_ready.set))
        except Exception as exc:
            if sdk.budget.failed.is_set():raise
            reason=getattr(exc,'code',None) or (str(exc) if isinstance(exc,ValueError) else None) or type(exc).__name__
            receipt['coreprofile_graphics'].update(status='unavailable',reason=reason[:128])
            statuses[source].update(status='unsupported',availability='unavailable',reason=reason[:128])
            if adapter is not None:
                try:
                    async with asyncio.timeout(min(.6,max(0,startup_remaining()-.05))):await adapter.stop_receiving()
                except Exception:statuses[source]['cleanup_error']='coreprofile_partial_start_cleanup_failed'
            return
        finally:
            if early_coreprofile and projector is None:
                from .dtx_budget import COREPROFILE_IDENTIFIER
                from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfoService
                # The SDK reserves a channel before awaiting the open reply.
                # Cancel a new reservation if it never became an owned service.
                for code,channel in list(connection._channels.items()):
                    if (code in channels_before or code in connection._services or channel.identifier not in
                            (COREPROFILE_IDENTIFIER,DeviceInfoService.IDENTIFIER)):
                        continue
                    try:
                        if channel.identifier==COREPROFILE_IDENTIFIER and getattr(adapter,'ingress',None) is not None:
                            retired=getattr(connection,'_perfcollect_retired_coreprofile',None)
                            if retired is None:
                                retired=connection._perfcollect_retired_coreprofile={}
                            retired[code]=adapter.ingress
                        async with asyncio.timeout(.5):
                            await connection.cancel_channel(channel)
                    except Exception:
                        statuses[source]['cleanup_error']='coreprofile_partial_open_cancel_unconfirmed'
        projectors[source]=projector
        statuses[source]['status']='running'
        receipt['coreprofile_graphics']['status']='running'
        startup_timing['source_ready_host_perf_ns'][source]=time.perf_counter_ns()
        start_source_tasks(source, adapter, projector)

    async def start_source(source):
        if lean and first_error is not None:raise RuntimeError(first_error['reason'])
        policy_source=policy['sources'][source]
        if not policy_source['enabled']:statuses[source]['status']='disabled_by_request';return
        if source=='network' and not binding.identity_gate:
            statuses[source].update(status='not_started_identity_unavailable',reason='No durable native Sysmon instance field; Sysmon itself remains usable')
            if policy_source['required']:raise ValueError('Required network native identity unavailable')
            return
        adapter=(_adapters or {}).get(source)
        if adapter is None:
            if source in ('app_frames','sysmon'):
                # Allow a bounded consumer/host scheduling pause inside the
                # existing freshness budget, retaining both two-slot queues.
                wait_s=min(2,policy['freshness']['max_oldest_pending_age_s'],policy['freshness']['max_observation_to_ack_s'])
                tap_options={'compact_process_attrs':True} if source=='sysmon' and compact_sysmon_attrs else {}
                adapter=TapSource(dvt,source,policy_source['interval_ms'],read_gate_wait_s=wait_s,
                    backpressure_snapshot=lambda:backpressure_snapshot(source),**tap_options)
            else:adapter=ServiceSource(dvt,source,config['pid'],policy_source['interval_ms'],
                preserve_network_cadence=source=='network' and network_recheck_s>0)
        adapters[source]=adapter
        startup_timing['source_start_began_host_perf_ns'][source]=time.perf_counter_ns()
        delayed_activity=source=='app_frames' and queue_reference_enabled and checked.get('wechat_queue_roles') is not None

        async def start_adapter():
            try:await adapter.start()
            except Exception as exc:
                if not policy_source['required'] and type(exc).__name__=='UnrecognizedSelectorError':
                    statuses[source].update(status='unsupported',reason=str(exc)[:512]);return False
                raise
            statuses[source]['status']='running'
            archive.sources[source].schema=getattr(adapter,'schema',None)
            selection=getattr(adapter,'process_schema_selection',None)
            if source=='sysmon' and selection is not None:
                statuses[source]['process_schema_selection']=selection
            startup_timing['source_tap_started_host_perf_ns'][source]=time.perf_counter_ns()
            return True

        if not delayed_activity and not await start_adapter():return
        projector=Projector(archive.sources[source],binding,process_attrs=getattr(adapter,'process_attrs',()),
            overhead=SysmonOverhead(overhead_bindings) if source=='sysmon' else None,meter=meter,
            synthetic=config.get('synthetic') is True,native_sysmon=formal_compact,
            network_attribution=receipt.get('wechat_network_attribution') if source=='network' else None)
        if source=='app_frames' and host_enqueue_enabled:
            from .host_enqueue_source import DIRECTORY,descriptor
            from .fps_candidates import decode_snapshot,process_fields
            try:
                row=decode_snapshot(checked.get('native_selected_row')) if config['app_id']=='com.tencent.xin' else None
                path=process_fields(row)['path'] if type(row) is dict else None
                identity=checked.get('instance_key')
                if (type(row) is dict and row.get('pid')==config['pid']
                        and row.get('name')=='WeChat' and type(path) is str and path.endswith('/WeChat.app/WeChat')
                        and type(identity) is str and bool(identity)):
                    output=Path(config['output']).parent/DIRECTORY
                    await workers['setup'].run(projector.frame.enable_host_enqueue,output,{'discovery_instance_key':identity})
                    receipt['host_enqueue_source']=descriptor('running')
                else:
                    receipt['host_enqueue_source']={**descriptor('ineligible_target'),
                        'reason':'fresh_selected_process_is_not_verified_wechat_host'}
            except Exception as exc:
                receipt['host_enqueue_source']={**descriptor('start_failed'),'error_type':type(exc).__name__}
        if source=='app_frames' and queue_reference_enabled:
            roles=checked.get('wechat_queue_roles') if config['app_id']=='com.tencent.xin' else None
            receipt['wechat_host_queue_sample']={'status':'identity_unavailable','source':'app_frames'}
            if roles is not None:
                try:
                    await workers['setup'].run(projector.frame.enable_wechat_queue_reference,roles)
                    receipt['wechat_host_queue_sample']={'status':'running','source':'app_frames',**roles}
                except Exception as exc:
                    receipt['wechat_host_queue_sample'].update(status='start_failed',reason=type(exc).__name__)
        projector.on_projection=lambda:loop.call_soon_threadsafe(projection_ready.set)
        projectors[source]=projector
        if delayed_activity:await start_adapter()
        startup_timing['source_ready_host_perf_ns'][source]=time.perf_counter_ns()
        start_source_tasks(source, adapter, projector)

    delivery_task=watch_task=validation_task=temperature_task=None
    manual_ready=None
    try:
        if network_state_enabled:
            if network_confirmation is None:
                from .network_state_sidecar import DIRECTORY, SessionConfirmation
                client = diagnostics_lockdown if diagnostics_lockdown is not None else getattr(dvt, 'lockdown', None)
                network_confirmation = SessionConfirmation(config, client, getattr(sdk, 'diagnostics', None),
                    output=Path(config['output']).parent/DIRECTORY)
                network_confirmation.allow_publication()
            startup_timing['network_state_scheduled_host_perf_ns'] = network_confirmation.scheduled_host_perf_ns
        async with asyncio.timeout(max(0,startup_remaining())):
            checked=await validate_target()
            if checked.get('pid')!=config['pid']:raise ValueError('Selected PID changed before start')
            startup_timing['initial_liveness_verified_host_perf_ns']=time.perf_counter_ns()
            await start_source('sysmon')
            if lean or coreprofile_enabled:
                # Sysmon publishes only after checking the target row and writing
                # its evidence. Its delivery need not wait for other sources.
                delivery_task=asyncio.create_task(deliver())
            if early_coreprofile:
                if stop_event is not None and stop_event.is_set():raise _StopRequested()
                await start_coreprofile()
            while not binding.sysmon_observed:
                if first_error is not None:raise RuntimeError(first_error['reason'])
                if early_coreprofile and stop_event is not None and stop_event.is_set():raise _StopRequested()
                await asyncio.sleep(.01)
            startup_timing['sysmon_target_seen_host_perf_ns']=(binding.first_sysmon_confirmed_host_perf_ns
                                                            if early_coreprofile else time.perf_counter_ns())
            if coreprofile_enabled:
                if early_coreprofile and stop_event is not None and stop_event.is_set():raise _StopRequested()
                await start_source('graphics');await start_source('network')
                if early_coreprofile:startup_controls_done.set()
                else:await start_coreprofile()
                source_started=time.perf_counter_ns()
            elif queue_reference_enabled and checked.get('wechat_queue_roles') is not None:
                # Finish shared DTX setup before Activity can start filling its two queues.
                await start_source('graphics');await start_source('network')
                await start_source('app_frames');source_started=time.perf_counter_ns()
            else:
                await start_source('app_frames');source_started=time.perf_counter_ns()
                await start_source('graphics');await start_source('network')
            if manual:
                required=[source for source in SOURCES if statuses[source]['required']]
                if first_error is not None or any(statuses[source]['status']!='running' for source in required):
                    raise ValueError('Required sources did not become ready')
                if on_ready({'format':MANUAL_READY_FORMAT,'run_id':policy['run_id'],'required_sources':required}) is not True:
                    raise ValueError('Manual capture ready event was not accepted')
                manual_ready=time.perf_counter_ns()
                startup_timing['manual_ready_host_perf_ns']=manual_ready
            startup_done=True
        if coreprofile_enabled and 'app_frames' not in projectors:
            source='app_frames';state=archive.sources[source]
            projector=CoreProfileProjector(state,binding,None,meter=meter,
                synthetic=config.get('synthetic') is True,on_projection=lambda:loop.call_soon_threadsafe(projection_ready.set))
            projectors[source]=projector
            await record_coreprofile_status(receipt['coreprofile_graphics']['reason'],terminal=True)
            await workers[source+'.raw'].run(state.finish_raw)
            await derive(source,projector)
        if temperature_enabled:
            transport = config['transport']
            kind = transport['kind']
            if config.get('synthetic') is True or kind not in ('usb', 'remote_pairing'):
                receipt['temperature_source']={'status':'unsupported_transport','scope':'device'}
            else:
                try:
                    from . import temperature_sidecar
                    output=Path(config['output']).parent/temperature_sidecar.DIRECTORY
                    receipt['temperature_source']=temperature_sidecar.descriptor(
                        'not_started', transport_kind=kind, **temperature_options)
                    if kind == 'remote_pairing':
                        # The reaped sidecar cannot borrow the live DVT worker's process-local RSD.
                        temperature_options.update(transport_kind=kind, endpoint=transport.get('endpoint'))
                    temperature_task=asyncio.create_task(temperature_sidecar.supervise(
                        output,transport['serial'],stop,**temperature_options))
                except Exception as exc:
                    receipt['temperature_source']={'status':'start_failed','scope':'device','error_type':type(exc).__name__}
        if delivery_task is None:delivery_task=asyncio.create_task(deliver())
        watch_task=asyncio.create_task(watch());validation_task=asyncio.create_task(validate_loop())
        deadline=None if manual else source_started+policy['duration_s']*1_000_000_000
        while not stop.is_set() and (deadline is None or time.perf_counter_ns()<deadline) and not (stop_event and stop_event.is_set()):
            if validation_task.done():await validation_task
            await asyncio.sleep(.02)
        if receipt['stop_reason'] is None:
            if stop_event and stop_event.is_set():receipt['stop_reason']='user_requested'
            elif manual:raise RuntimeError('Manual capture stopped without a stop reason')
            else:receipt['stop_reason']='diagnostic_elapsed' if policy['mode']=='receive_diagnostic' else 'duration_elapsed'
    except _StopRequested:
        receipt['stop_reason']='user_requested'
    except asyncio.CancelledError as exc:fail(exc,'parent_cancel');receipt['stop_reason']='parent_terminated';raise
    except Exception as exc:fail(exc,'startup' if not startup_done else 'capture')
    finally:
        shutdown_started=loop.time()
        stop.set()
        binding.close_network_waits()
        if startup_controls_done is not None:startup_controls_done.set()
        if network_confirmation is not None:
            network_confirmation.request_stop()
        receivers=[group.receive for group in source_tasks.values()]
        derivers=[group.derive for group in source_tasks.values()]
        try:
            async with asyncio.timeout(policy['stop_grace_s']):await asyncio.gather(*receivers,return_exceptions=True)
        except Exception as exc:fail(exc,'stop_grace')
        raw_done.set()
        for ready in source_ready.values():ready.set()
        derive_deadline=asyncio.get_running_loop().time()+policy['derive_grace_s']
        try:
            async with asyncio.timeout_at(derive_deadline):await asyncio.gather(*derivers,return_exceptions=True)
        except Exception as exc:fail(exc,'derive_grace')
        derived_done.set()
        projection_ready.set()
        if delivery_task is not None:
            try:
                async with asyncio.timeout_at(derive_deadline):await delivery_task
            except Exception as exc:fail(exc,'delivery_grace')
        cleanup_tasks=[task for group in source_tasks.values() for task in (group.receive, group.derive)]
        cleanup_tasks.extend((delivery_task,watch_task,validation_task))
        for task in cleanup_tasks:
            if task is not None and not task.done():task.cancel()
        await asyncio.gather(*(t for t in cleanup_tasks if t is not None),return_exceptions=True)
        unsettled=any(worker.unsettled for worker in workers.values())
        for source,adapter in reversed(list(adapters.items())):
            if source not in owners:
                try:
                    async with asyncio.timeout(policy['stop_grace_s']):await adapter.stop_receiving()
                except Exception as exc:
                    if statuses[source]['status']!='unsupported':fail(exc,source+'.partial_start_cleanup')
            try:
                termination=adapter.cleanup();statuses[source]['termination']=termination
                source_error=termination.get('source_error') if isinstance(termination,dict) else None
                if source_error is not None:
                    observed=source_error.get('observed_perf_counter_ns',time.perf_counter_ns())
                    if coreprofile_enabled and source=='app_frames' and not sdk.budget.failed.is_set():
                        coreprofile_unavailable(source_error['code'])
                    elif first_error is None or observed<first_error['observed_host_perf_ns']:
                        first_error={**source_error,'observed_host_perf_ns':observed,'stage':source+'.source'}
            except Exception as exc:fail(exc,source+'.observer_cleanup')
        sysmon_projector=projectors.get('sysmon')
        if sysmon_projector is not None and sysmon_projector.sysmon_decoder is not None:
            statuses['sysmon']['decoder']=sysmon_projector.sysmon_decoder.receipt()
        for source,state in archive.sources.items():
            statuses[source].update(source_messages_received=source_received[source],source_messages_archived=state.confirmed_seq,
                source_messages_fully_derived=state.derived_seq,source_observations=state.observations,
                requested_interval_ms=policy['sources'][source]['interval_ms'],raw_sealed=state.raw_seals,derived_sealed=state.derived_seals)
        if temperature_task is not None:
            # The optional child shares the stop/derive horizon. A slow spawn
            # or shutdown cannot consume the later archive finalize allowance.
            deadline=(shutdown_started+policy['stop_grace_s']+policy['derive_grace_s']
                      -temperature_sidecar.REAP_GRACE_S-temperature_sidecar.RECOVERY_ALLOWANCE_S)
            try:
                async with asyncio.timeout_at(deadline):
                    receipt['temperature_source']=await temperature_task
            except TimeoutError:
                receipt['temperature_source'].update(status='stop_budget_exhausted')
            except Exception as exc:
                receipt['temperature_source'].update(status='supervision_failed',error_type=type(exc).__name__)
        if network_confirmation is not None:
            receipt['network_state_source'] = await network_confirmation.finish(
                shutdown_started + policy['stop_grace_s'] + policy['derive_grace_s'])
        unknown_tails=[]
        for source,status in statuses.items():
            handoff=status.get('read_handoff')
            if handoff is None:
                if source in owners:
                    status['tail_integrity']={'status':'unknown','terminal_error_accepted':False,
                        'basis':'owned source has no completed read-handoff receipt'}
                    unknown_tails.append(source)
                continue
            termination=status.get('termination') or {}
            tap_proof=(termination.get('integrity') or {}).get('status')=='local_cancel_reply_and_queues_drained'
            if source=='sysmon':tap_proof=tap_proof and (
                (termination.get('integrity') or {}).get('source_stop_reply_required') is True and
                (termination.get('integrity') or {}).get('source_stop_reply_observed') is True)
            queues=termination.get('queues') or {}
            service_proof=termination.get('closed') is True and termination.get('cancel_reply_observed') is True and (
                queues.get('channel_closed') is True and queues.get('channel_qsize')==0 and queues.get('payload_pending')==0
                and queues.get('serial_handler_active') is False)
            known_end=handoff.get('terminal_error') in (None,'EOFError','QueueShutDown','QueueShutDownError')
            complete=(handoff.get('retained_result') is None and not handoff.get('unsettled') and
                handoff.get('cancel_requests')==0 and known_end and (tap_proof or service_proof) and
                archive.sources[source].raw_done and
                status['source_messages_received']==status['source_messages_archived'] and
                not termination.get('source_error'))
            network=termination.get('network_read')
            if source=='network':complete=complete and isinstance(network,dict) and (
                network['RPC_started']==network['RPC_completed']==network['responses_returned']==status['source_messages_archived']
                and network['RPC_cancelled']==0 and network['RPC_inflight'] is False)
            if coreprofile_enabled and source=='app_frames':
                ingress=termination.get('ingress') or {}
                gap_archived=projectors[source].terminal_reason==INGRESS_GAP
                if ingress.get('dropped_data_messages') and not gap_archived:complete=False
            status['tail_integrity']={'status':'confirmed_drained' if complete else 'unknown',
                'terminal_error_accepted':bool(complete and handoff.get('terminal_error')),
                'basis':'owned cancel reply + empty payload queues + no retained/cancelled read + archived accepted prefix'}
            if not complete:unknown_tails.append(source)
        rejection=sdk.budget.rejection
        if first_error is not None and isinstance(rejection,dict) and rejection.get('origin') is not None:
            first_error={**first_error,'transport_origin':rejection['origin'],'failure_domain':'shared_dtx',
                'observer_stage':first_error['stage']}
        first_ack=delivery.first_ACK_perf_ns
        ack_latencies=delivery.latencies.snapshot()
        if formal_compact:
            max_ack_age=max((stage['max_ns'] for stage in ack_latencies['stages'].values()),default=0)/1e9
            fresh=policy['freshness']
            freshness['warned'] |= max_ack_age>fresh['warn_observation_to_ack_s']
            freshness['age_limit_exceeded'] |= max_ack_age>min(fresh['max_oldest_pending_age_s'],fresh['max_observation_to_ack_s'])
        startup_timing['first_receiver_ACK_host_perf_ns']=first_ack
        receipt.update(error=first_error,sources=statuses,elapsed_s=(time.perf_counter_ns()-started)/1e9,
            startup_timing=startup_timing,
            delivery={'confirmed_points':delivery.count,'observed_ACKs':delivery.observed_ACKs,'locally_confirmed_ACKs':delivery.ACKs,
                'ack_observed_not_locally_confirmed':delivery.observed_ACKs-delivery.ACKs,'last_confirmed_point_seq':delivery.count-1,
                'last_confirmed_ACK_seq':delivery.ACKs-1},archive=archive.budget.snapshot(),collector_overhead=meter.snapshot(),
                wire_budget=sdk.budget.snapshot(),unsettled_io_requires_parent_reap=unsettled,
                freshness={**freshness,'observation_to_ACK':ack_latencies,
                    'first_metric_start_to_ACK_s':(first_ack-source_started)/1e9
                        if first_ack is not None and source_started is not None and first_ack>=source_started else None})
        receipt['source_data_flow']={'basis':'admitted native bytes; enqueue at owned read, consume after source executor',
            'clock_domain':'host.perf_counter','origin_host_perf_ns':flow_origin,
            'bucket_width_s':1,'recent_bucket_limit':24,'sources':{
                name:{**flow,'buckets':list(flow['buckets'])} for name,flow in data_flow.items()}}
        if coreprofile_enabled and 'app_frames' in projectors:
            if unsettled:
                receipt['coreprofile_graphics'].update(status='unsealed',reason='unsettled_capture_worker')
            else:
                core=projectors['app_frames'].receipt()
                if statuses['app_frames'].get('availability')=='unavailable':
                    core.update(status='partial' if core['emitted_windows'] else 'unavailable',
                                reason=statuses['app_frames']['reason'])
                elif core['status'] in ('unavailable','partial'):
                    statuses['app_frames'].update(availability='unavailable',reason=core['reason'])
                elif 'app_frames' in unknown_tails:
                    core.update(status='partial',reason='coreprofile_local_tail_unconfirmed')
                receipt['coreprofile_graphics'].update(core,remote_tail='unknown',
                    ingress=(statuses['app_frames'].get('termination') or {}).get('ingress'),
                    recovery=(statuses['app_frames'].get('termination') or {}).get('recovery'))
        if not coreprofile_enabled and 'app_frames' in projectors and not unsettled:
            frame=projectors['app_frames'].frame
            receipt['native_activity']={'stream_ABI':2,'protocol_resets':0,'metrics':frame.decoder.metrics(),
                'argument_matches':frame.argument_matches,'argument_mismatches':frame.argument_mismatches,
                'parameter_records_pending':len(frame.expected),'orphan_parameters':len(frame.orphans),
                'input_byte_limit':frame.decoder.input_quota,'selected_row_limit':frame.decoder.selected_quota,
                'live_bytes_limit':frame.decoder.capacity.live_bytes}
            selected=receipt['native_activity']['metrics']['selected_rows']
            observations=archive.sources['app_frames'].observations
            if first_error is None and selected==0:
                frame_status='no_selected_target_frame_events'
            elif first_error is None and observations==0:
                frame_status='no_selected_target_frame_windows'
            else:
                frame_status='windows_emitted' if observations else 'capture_incomplete'
            receipt['app_frame_coverage']={'status':frame_status,'target_pid':config['pid'],
                'selected_rows':selected,'frame_window_observations':observations,
                'per_frame_timing':{'availability':'unavailable',
                    'reason':'activity_presented_frame_stats_supplies_aggregate_windows_not_individual_presentations'}}
            from .continuous_native import verify_artifacts
            receipt['native_activity']['artifacts']=verify_artifacts()
        optional_missing=any(statuses[s]['status'] in ('unsupported','not_started_identity_unavailable') or
            statuses[s].get('availability')=='unavailable' for s in SOURCES)
        receipt['tail_integrity']={'status':'unknown' if unknown_tails else 'confirmed_drained','unknown_sources':unknown_tails}
        if first_error is None:receipt['status']='degraded' if optional_missing or unknown_tails else 'stopped' if receipt['stop_reason']=='user_requested' else 'completed'
        def finalize():
            if not unsettled:
                app_frames=projectors.get('app_frames')
                if host_enqueue_enabled and app_frames is not None and app_frames.frame.host_enqueue is not None:
                    try:
                        receipt['host_enqueue_source']=app_frames.frame.finish_host_enqueue(
                            first_error is None and 'app_frames' not in unknown_tails)
                    except Exception as exc:
                        receipt['host_enqueue_source'].update(status='seal_failed',error_type=type(exc).__name__)
                reference=app_frames.frame.wechat_queue_reference if app_frames is not None and app_frames.frame is not None else None
                if reference is not None:
                    receipt['wechat_host_queue_sample'].update(
                        status=('failed' if reference.error else 'partial' if 'app_frames' in unknown_tails
                                else 'complete' if reference.counts['observed_windows'] else 'no_queue_windows'),
                        reason=reference.error,counts=dict(reference.counts))
                for projector in projectors.values():projector.close()
                for state in archive.sources.values():state.close_files()
                delivery.close_files()
            if unsettled:
                if receipt.get('host_enqueue_source',{}).get('status')=='running':
                    receipt['host_enqueue_source'].update(status='unsealed',reason='unsettled_activity_worker')
                if receipt.get('wechat_host_queue_sample',{}).get('status')=='running':
                    reference=projectors['app_frames'].frame.wechat_queue_reference
                    receipt['wechat_host_queue_sample'].update(status='unsealed',reason=reference.error or
                        'unsettled_capture_worker',counts=dict(reference.counts))
                receipt['archive_accounting']='snapshot_before_final_manifest; unsettled worker may still write'
                archive.atomic_json(archive.root/'manifest.json',receipt)
            else:archive.final_manifest(receipt)
            if not unsettled:archive.close()
        workers['setup'].timeout=policy['finalize_grace_s']
        try:await workers['setup'].run(finalize)
        except Exception as exc:fail(exc,'finalize');receipt['error']=first_error;receipt['status']='failed'
        for worker in workers.values():worker.close()
    return receipt
