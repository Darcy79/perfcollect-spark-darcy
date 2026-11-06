"""Explicit continuous multi-source capture on the caller-owned SDK/DVT."""
import asyncio
import time
import types
import importlib
from dataclasses import replace

from . import activity_frame_probe as probe
from .activity_read_owner import ActivityReadOwner,WAITING
from .activity_stages import StageWorker
from .capture_overhead import PipelineOverhead,SysmonOverhead
from .continuous_contract import validate_request
from .continuous_codec import encode
from .continuous_storage import Archive,DeliveryArchive,SOURCES
from .continuous_projection import Projector,Binding
from .continuous_sources import TapSource,ServiceSource


def configure_wire(sdk,config,*,connection=None):
    from .capacity import BOUNDED_CAPACITY
    from .dtx_budget import configure_dtx_capacity,CONTINUOUS_ASSEMBLY_BYTES
    state=sdk.budget;state.enable_stream();limits=config['limits'];original=state.snapshot
    state.select_transport_profile('continuous_metrics_v1')
    if getattr(state,'continuous_metrics_used',False):raise ValueError('Continuous capture requires a fresh worker SDK budget')
    state.continuous_metrics_used=True
    if connection is not None:state.bind_connection(connection)
    # Reuse reviewed per-message/resident shape bounds, not any short-session
    # duration, archive, observation or cumulative wire limits.
    state.capacity=replace(BOUNDED_CAPACITY,assembly=CONTINUOUS_ASSEMBLY_BYTES)
    bindings=types.SimpleNamespace(**{key:importlib.import_module('pymobiledevice3.dtx.'+module)
        for key,module in [('reader','_reader'),('fragmenter','fragmenter'),('structs','structs')]})
    configure_dtx_capacity(bindings,state)
    def charge(self,size):
        self.fragments+=1;self.wire_bytes+=size;self.progress_wire_bytes+=size;self.progress_fragments+=1
        self.check_wire_limits(limits['max_wire_bytes'],limits['max_wire_fragments'])
    def snapshot():
        result=original();result['stream_budget'].update(profile='continuous_metrics_v1',
            session_wire_limit=limits['max_wire_bytes'],session_fragment_limit=limits['max_wire_fragments'])
        return result
    state.charge=types.MethodType(charge,state);state.snapshot=snapshot


async def run_continuous_metrics_owned(dvt,sdk,config,*,emit,validate_target,stop_event=None,
                                      _adapters=None,overhead_bindings=()):
    """Source owners remain alive through stop-tail drain. emit ACKs one point.

    Public worker owns the deadline/reap and DVT/RSD/USB teardown. This API
    registers no launcher and never opens a provider. Synthetic adapters need
    config.synthetic=True; the SDK fixture itself may still use real channels.
    """
    probe.validate_capture(config)
    request=validate_request({key:config[key] for key in ('profile','continuous')});policy=request['continuous']
    startup_origin=config.get('_startup_started_host_perf_ns',time.perf_counter_ns())
    if type(startup_origin) is not int:raise ValueError('Internal startup origin must be host perf nanoseconds')
    def startup_remaining():
        return (startup_origin+policy['startup_timeout_s']*1_000_000_000-time.perf_counter_ns())/1e9
    if _adapters is not None and config.get('synthetic') is not True:raise ValueError('Injected adapters require synthetic=True')
    target=config.get('target') or {'device_id':config['transport'].get('serial','owned-rsd'),
        'app_id':config['app_id'],'process_id':config['pid'],'target_generation':0,'process_instance':None}
    if type(target) is not dict or target['process_id']!=config['pid'] or target['app_id']!=config['app_id']:raise ValueError('Continuous selected target differs')
    if getattr(dvt,'_ios_target_preparation',False) or getattr(dvt,'_perfcollect_app_sync_active',False):raise ValueError('Owned DVT is already in use')
    connection=dvt.dtx
    if getattr(connection,'_continuous_metrics_used',False):raise ValueError('Continuous capture requires a fresh owned DVT')
    connection._continuous_metrics_used=True
    probe.verify_sdk_contract()
    from .sdk_contract import verify_sources
    verify_sources(manifest_name='sdk_contract_graphics_11_32_0.json')
    verify_sources(manifest_name='sdk_contract_network_11_32_0.json')
    configure_wire(sdk,policy,connection=connection);meter=PipelineOverhead();stop=asyncio.Event();raw_done=asyncio.Event();derived_done=asyncio.Event()
    source_stop={source:asyncio.Event() for source in SOURCES}
    workers={name:StageWorker(name,meter.wall) for name in ['setup','delivery','metadata']+
        [source+'.raw' for source in SOURCES]+[source+'.derive' for source in SOURCES]}
    try:
        async with asyncio.timeout(max(0,startup_remaining())):archive=await workers['setup'].run(Archive,config['output'],request)
    except BaseException:
        for worker in workers.values():worker.close()
        raise
    loop=asyncio.get_running_loop();source_ready={s:asyncio.Event() for s in SOURCES};projection_ready=asyncio.Event()
    archive.budget.wall_timings=meter.wall;archive.budget.cpu_timings=meter.thread_cpu
    binding=Binding(target);delivery=DeliveryArchive(archive,emit);projectors={};owners={};adapters={};tasks=[]
    statuses={s:{'required':policy['sources'][s]['required'],'enabled':policy['sources'][s]['enabled'],
        'status':'not_started'} for s in SOURCES}
    source_received={s:0 for s in SOURCES};last_read={s:None for s in SOURCES};raw_pending={s:None for s in SOURCES}
    first_error=None;started=time.perf_counter_ns();source_started=None
    freshness={'warned':False,'maximum_oldest_pending_age_s':0,'backlog_data_bytes_peak':0,'public_render_latency':'not_measured_by_worker'}
    receipt={'format':'ios-continuous-receipt-v1','run_id':policy['run_id'],'profile':request['profile'],
        'status':'failed','stop_reason':None,'error':None,'outer_owner_audit':{'status':'pending'}}
    startup_done=False
    if hasattr(validate_target,'set_stage_worker'):validate_target.set_stage_worker(workers['metadata'],meter.wall)

    def fail(exc,stage):
        nonlocal first_error
        observed=getattr(exc,'_probe_observed_perf_ns',time.perf_counter_ns())
        error={'type':type(exc).__name__,'reason':str(exc)[:512],'stage':stage,'observed_host_perf_ns':observed}
        if first_error is None or observed<first_error['observed_host_perf_ns']:first_error=error
        reason=str(exc)
        category='storage_budget_exhausted' if reason.startswith('storage_budget_exhausted') else 'storage_low_space' if reason.startswith('storage_low_space') else 'source_error'
        receipt['stop_reason']=receipt['stop_reason'] or category;stop.set()

    def archive_item(source,kind,payload,observed):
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

    def progress(source):
        state=archive.sources[source]
        if last_read[source] is None:return
        pending=raw_pending[source]
        projected=projectors.get(source)
        if projected is not None and projected.oldest_pending is not None:pending=min(pending,projected.oldest_pending) if pending is not None else projected.oldest_pending
        meter.progress(source,received=source_received[source],archived=state.confirmed_seq,derived=state.derived_seq,
            received_bytes=state.total_native_bytes,archived_bytes=state.total_native_bytes,derived_bytes=state.derived_native_bytes,
            observed_host_perf_ns=last_read[source],oldest_pending_age_ns=max(0,time.perf_counter_ns()-pending) if pending is not None else 0)

    async def receiver(source,adapter):
        async def read():
            item=await adapter.read()
            kind,payload=item[:2];observed=item[2] if len(item)==3 else time.perf_counter_ns()
            source_received[source]+=1;last_read[source]=observed
            return kind,payload
        owner=ActivityReadOwner(read,budget=sdk.budget);owners[source]=owner
        closing=None
        try:
            while True:
                if (stop.is_set() or source_stop[source].is_set()) and closing is None:
                    async def close_owned():
                        async with asyncio.timeout(policy['stop_grace_s']):await adapter.stop_receiving()
                    closing=asyncio.create_task(close_owned())
                if closing is not None and closing.done() and not owner.pending and not adapter.pending():
                    await closing;break
                item=await owner.poll(.02 if closing else .1,monitor_budget=closing is None)
                if item is WAITING:
                    if closing is not None and closing.done() and not owner.pending and not adapter.pending():await closing;break
                    continue
                kind,payload=item;observed=last_read[source]
                raw_pending[source]=observed
                try:await workers[source+'.raw'].run(archive_item,source,kind,payload,observed,seq=archive.sources[source].confirmed_seq+1)
                except BaseException as exc:owner.reject_delivery(exc);raise
                owner.commit();raw_pending[source]=None;source_ready[source].set();progress(source);sdk.budget.mark_durable_progress()
        except Exception as exc:
            normal_end=closing is not None and (isinstance(exc,EOFError) or type(exc).__name__ in ('QueueShutDown','QueueShutDownError'))
            if not normal_end:fail(exc,source+'.receive')
        finally:
            if closing is None:
                async def close_after_failure():
                    async with asyncio.timeout(policy['stop_grace_s']):await adapter.stop_receiving()
                closing=asyncio.create_task(close_after_failure())
            try:await closing
            except Exception as exc:fail(exc,source+'.close')
            statuses[source]['read_handoff']=await owner.close()
            if not workers[source+'.raw'].unsettled:
                try:await workers[source+'.raw'].run(archive.sources[source].finish_raw)
                except Exception as exc:fail(exc,source+'.raw_seal');archive.sources[source].raw_done=True
            statuses[source]['status']='stopped' if first_error is None else 'ended_with_session_error'
            source_ready[source].set()

    async def derive(source,projector):
        state=archive.sources[source]
        try:
            while not state.raw_done or state.derived_seq<state.confirmed_seq:
                if state.derived_seq<state.confirmed_seq:
                    def work():
                        entry=state.read_next()
                        if entry is not None:
                            with meter.span(source,'derive',entry['source_seq']):projector.process(entry)
                        return projector.source_unavailable
                    unavailable=await workers[source+'.derive'].run(work)
                    if unavailable is not None:
                        if source!='network' or policy['sources'][source]['required']:
                            raise ValueError('Required network source unavailable: '+unavailable['reason'])
                        if not source_stop[source].is_set():
                            # Lifecycle remains stopped after drain, so public
                            # termination/ACK checks still apply to this source.
                            statuses[source].update(availability='unavailable',reason=unavailable['reason'],source_unavailable=unavailable)
                            source_stop[source].set()
                    progress(source)
                else:
                    source_ready[source].clear()
                    # Publish watermark before signaling. Recheck after clear
                    # so a coalesced cross-thread completion cannot be lost.
                    if state.raw_done or state.derived_seq<state.confirmed_seq:continue
                    await source_ready[source].wait()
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
            try:await asyncio.wait_for(stop.wait(),5)
            except TimeoutError:
                if (binding.native_instance is not None and binding.last_process_observed is not None and
                    time.perf_counter_ns()-binding.last_process_observed<5_000_000_000):continue
                current=await asyncio.wait_for(validate_target(),2)
                if current.get('pid')!=config['pid'] or current.get('instance_key')!=initial.get('instance_key'):raise ValueError('Selected process identity changed')

    async def watch():
        expected=time.perf_counter_ns()+20_000_000;violation=None
        while not derived_done.is_set():
            await asyncio.sleep(.02);now=time.perf_counter_ns();meter.wall.observe('event_loop.lag',max(0,now-expected));expected=now+20_000_000
            pending=[p.oldest_pending for p in projectors.values() if p.oldest_pending is not None]
            pending.extend(t for t in raw_pending.values() if t is not None)
            if delivery.pending_observed is not None:pending.append(delivery.pending_observed)
            age=(now-min(pending))/1e9 if pending else 0
            backlog=sum(s.total_native_bytes-s.derived_native_bytes for s in archive.sources.values())
            fresh=policy['freshness']
            freshness['maximum_oldest_pending_age_s']=max(freshness['maximum_oldest_pending_age_s'],age)
            freshness['backlog_data_bytes_peak']=max(freshness['backlog_data_bytes_peak'],backlog)
            if age>fresh['warn_observation_to_ack_s']:freshness['warned']=True
            bad=age>min(fresh['max_oldest_pending_age_s'],fresh['max_observation_to_ack_s']) or backlog>fresh['max_backlog_data_bytes']
            if bad:
                if violation is None:violation=now
                elif (now-violation)/1e9>=fresh['violation_grace_s']:
                    receipt['stop_reason']='freshness_budget_exceeded';fail(ValueError('freshness_budget_exceeded'),'freshness');return
            else:violation=None

    async def start_source(source):
        policy_source=policy['sources'][source]
        if not policy_source['enabled']:statuses[source]['status']='disabled_by_request';return
        if source=='network' and not binding.identity_gate:
            statuses[source].update(status='not_started_identity_unavailable',reason='No durable native Sysmon instance field; Sysmon itself remains usable')
            if policy_source['required']:raise ValueError('Required network native identity unavailable')
            return
        adapter=(_adapters or {}).get(source)
        if adapter is None:adapter=TapSource(dvt,source,policy_source['interval_ms']) if source in ('app_frames','sysmon') else ServiceSource(dvt,source,config['pid'],policy_source['interval_ms'])
        adapters[source]=adapter
        try:await adapter.start()
        except Exception as exc:
            if not policy_source['required'] and type(exc).__name__=='UnrecognizedSelectorError':
                statuses[source].update(status='unsupported',reason=str(exc)[:512]);return
            raise
        statuses[source]['status']='running'
        archive.sources[source].schema=getattr(adapter,'schema',None)
        projector=Projector(archive.sources[source],binding,process_attrs=getattr(adapter,'process_attrs',()),
            overhead=SysmonOverhead(overhead_bindings) if source=='sysmon' else None,meter=meter,synthetic=config.get('synthetic') is True)
        projector.on_projection=lambda:loop.call_soon_threadsafe(projection_ready.set)
        projectors[source]=projector
        tasks.extend([asyncio.create_task(receiver(source,adapter)),asyncio.create_task(derive(source,projector))])

    delivery_task=watch_task=validation_task=None
    try:
        async with asyncio.timeout(max(0,startup_remaining())):
            checked=await validate_target()
            if checked.get('pid')!=config['pid']:raise ValueError('Selected PID changed before start')
            await start_source('sysmon')
            while not binding.sysmon_observed:
                if first_error is not None:raise RuntimeError(first_error['reason'])
                await asyncio.sleep(.01)
            await start_source('app_frames');source_started=time.perf_counter_ns()
            await start_source('graphics');await start_source('network');startup_done=True
        delivery_task=asyncio.create_task(deliver());watch_task=asyncio.create_task(watch());validation_task=asyncio.create_task(validate_loop())
        deadline=source_started+policy['duration_s']*1_000_000_000
        while not stop.is_set() and time.perf_counter_ns()<deadline and not (stop_event and stop_event.is_set()):
            if validation_task.done():await validation_task
            await asyncio.sleep(.02)
        if receipt['stop_reason'] is None:
            receipt['stop_reason']='user_requested' if stop_event and stop_event.is_set() else 'diagnostic_elapsed' if policy['mode']=='receive_diagnostic' else 'duration_elapsed'
    except asyncio.CancelledError as exc:fail(exc,'parent_cancel');receipt['stop_reason']='parent_terminated';raise
    except Exception as exc:fail(exc,'startup' if not startup_done else 'capture')
    finally:
        stop.set()
        receivers=tasks[::2];derivers=tasks[1::2]
        try:
            async with asyncio.timeout(policy['stop_grace_s']):await asyncio.gather(*receivers,return_exceptions=True)
        except Exception as exc:fail(exc,'stop_grace')
        raw_done.set()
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
        for task in [*tasks,delivery_task,watch_task,validation_task]:
            if task is not None and not task.done():task.cancel()
        await asyncio.gather(*(t for t in [*tasks,delivery_task,watch_task,validation_task] if t is not None),return_exceptions=True)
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
                    if first_error is None or observed<first_error['observed_host_perf_ns']:
                        first_error={**source_error,'observed_host_perf_ns':observed,'stage':source+'.source'}
            except Exception as exc:fail(exc,source+'.observer_cleanup')
        for source,state in archive.sources.items():
            statuses[source].update(source_messages_received=source_received[source],source_messages_archived=state.confirmed_seq,
                source_messages_fully_derived=state.derived_seq,source_observations=state.observations,
                requested_interval_ms=policy['sources'][source]['interval_ms'],raw_sealed=state.raw_seals,derived_sealed=state.derived_seals)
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
                status['source_messages_received']==status['source_messages_archived'] and
                not termination.get('source_error'))
            network=termination.get('network_read')
            if source=='network':complete=complete and isinstance(network,dict) and (
                network['RPC_started']==network['RPC_completed']==network['responses_returned']==status['source_messages_archived']
                and network['RPC_cancelled']==0 and network['RPC_inflight'] is False)
            status['tail_integrity']={'status':'confirmed_drained' if complete else 'unknown',
                'terminal_error_accepted':bool(complete and handoff.get('terminal_error')),
                'basis':'owned cancel reply + empty payload queues + no retained/cancelled read + archived observed replies'}
            if not complete:unknown_tails.append(source)
        rejection=sdk.budget.rejection
        if first_error is not None and isinstance(rejection,dict) and rejection.get('origin') is not None:
            first_error={**first_error,'transport_origin':rejection['origin'],'failure_domain':'shared_dtx',
                'observer_stage':first_error['stage']}
        receipt.update(error=first_error,sources=statuses,elapsed_s=(time.perf_counter_ns()-started)/1e9,
            delivery={'confirmed_points':delivery.count,'observed_ACKs':delivery.observed_ACKs,'locally_confirmed_ACKs':delivery.ACKs,
                'ack_observed_not_locally_confirmed':delivery.observed_ACKs-delivery.ACKs,'last_confirmed_point_seq':delivery.count-1,
                'last_confirmed_ACK_seq':delivery.ACKs-1},archive=archive.budget.snapshot(),collector_overhead=meter.snapshot(),
                wire_budget=sdk.budget.snapshot(),unsettled_io_requires_parent_reap=unsettled,
                freshness={**freshness,'observation_to_ACK':delivery.latencies.snapshot(),
                    'first_metric_start_to_ACK_s':(delivery.first_ACK_perf_ns-source_started)/1e9 if delivery.first_ACK_perf_ns is not None and source_started is not None else None})
        if 'app_frames' in projectors and not unsettled:
            frame=projectors['app_frames'].frame
            receipt['native_activity']={'stream_ABI':2,'protocol_resets':0,'metrics':frame.decoder.metrics(),
                'argument_matches':frame.argument_matches,'argument_mismatches':frame.argument_mismatches,
                'parameter_records_pending':len(frame.expected),'orphan_parameters':len(frame.orphans),
                'input_byte_limit':frame.decoder.input_quota,'selected_row_limit':frame.decoder.selected_quota,
                'live_bytes_limit':frame.decoder.capacity.live_bytes}
            from .continuous_native import verify_artifacts
            receipt['native_activity']['artifacts']=verify_artifacts()
        optional_missing=any(statuses[s]['status'] in ('unsupported','not_started_identity_unavailable') or
            statuses[s].get('availability')=='unavailable' for s in SOURCES)
        receipt['tail_integrity']={'status':'unknown' if unknown_tails else 'confirmed_drained','unknown_sources':unknown_tails}
        if first_error is None:receipt['status']='degraded' if optional_missing or unknown_tails else 'stopped' if receipt['stop_reason']=='user_requested' else 'completed'
        def finalize():
            if not unsettled:
                for projector in projectors.values():projector.close()
                for state in archive.sources.values():state.close_files()
                delivery.close_files()
            if unsettled:
                receipt['archive_accounting']='snapshot_before_final_manifest; unsettled worker may still write'
                archive.atomic_json(archive.root/'manifest.json',receipt)
            else:archive.final_manifest(receipt)
            if not unsettled:archive.close()
        workers['setup'].timeout=policy['finalize_grace_s']
        try:await workers['setup'].run(finalize)
        except Exception as exc:fail(exc,'finalize');receipt['error']=first_error;receipt['status']='failed'
        for worker in workers.values():worker.close()
    return receipt
