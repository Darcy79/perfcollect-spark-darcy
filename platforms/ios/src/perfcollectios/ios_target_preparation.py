"""Android-style candidate preparation; Sysmon ends before single-source FPS.

Borrowed DVT only. No phone opener, launch, retry, per-PID sampling or UI.
"""
import asyncio
from dataclasses import asdict
from fractions import Fraction
import json
from pathlib import Path
import time

from . import activity_frame_probe as activity
from .app_sync_diagnostic import (BorrowedDvt, Ledger, StartupAudit, discover_owned,
    _decode_packet, _rows, error, json_bytes)
from .fps_candidates import ProcessCatalog, process_fields, digest
from .native_packets import encode_native
from .capacity import BOUNDED_PROFILE
from .dtx_budget import configure_dtx_capacity
from .sysmon_profiles import schema_names, standard_tap_schema

CPU_FIELDS=('cpuTotalUser','cpuTotalSystem','procAge')
IDENTITY_FIELDS=('uniqueID','startAbsTime')


def uint(value):return type(value) is int and 0<=value<2**64


def instance_of(row):
    return {k:row[k] for k in IDENTITY_FIELDS if row.get(k) is not None}


def discovery_instance(row):
    return {k:row[k] for k in ('uniqueID','startAbsTime','startDate') if row.get(k) is not None}


class ShortWindow:
    """Two endpoint counters, not lifetime average CPU or all-system ranking."""
    def __init__(self):self.states={};self.samples=0

    def accept(self,row,attributes,packet_seq):
        if 'Processes' not in row:return
        processes=row['Processes']
        if type(processes) is not dict:raise ValueError('Invalid Sysmon Processes')
        self.samples+=1
        dead=row.get('DeadProcesses',[]) if row.get('Type')==5 else []
        for pid in dead:
            if pid in self.states:self.states[pid]['changed']=True
        seen=set()
        for raw_pid,values in processes.items():
            if not isinstance(values,(list,tuple)) or len(values)!=len(attributes):raise ValueError('Full process schema mismatch')
            fields=dict(zip(attributes,values));pid=fields.get('pid')
            if type(pid) is not int or pid<=0 or raw_pid not in (pid,str(pid)) or pid in seen:raise ValueError('Ambiguous/mismatched PID')
            seen.add(pid)
            endpoint={k:fields.get(k) for k in (*CPU_FIELDS,*IDENTITY_FIELDS,'physFootprint','ppid','parentUniqueID','cpuUsage')}
            endpoint['packet_seq']=packet_seq
            state=self.states.setdefault(pid,{'first':endpoint,'last':endpoint,'count':0,'changed':False})
            old=instance_of(state['first']);now=instance_of(endpoint)
            if old and now and old!=now:state['changed']=True
            state['last']=endpoint;state['count']+=1
        if len(self.states)>4096:raise ValueError('Preparation process count limit')

    def metrics(self,pid):
        state=self.states.get(pid)
        missing={'value':None,'status':'not_acquired'}
        if state is None:return {'cpu':dict(missing),'memory':dict(missing),'native_instance':{}}
        first,last=state['first'],state['last'];identity=instance_of(last)
        status='process_restarted' if state['changed'] else 'not_acquired'
        cpu={'value':None,'status':status,'unit':'percent_of_one_core','statistic':'short_window_counter_delta',
             'raw_counter_fields':list(CPU_FIELDS),'packet_sequences':[first['packet_seq'],last['packet_seq']]}
        if not state['changed'] and state['count']>=2 and identity and identity==instance_of(first) and all(uint(x.get(k)) for x in (first,last) for k in CPU_FIELDS):
            age=last['procAge']-first['procAge']
            user=last['cpuTotalUser']-first['cpuTotalUser'];system=last['cpuTotalSystem']-first['cpuTotalSystem']
            if age>0 and user>=0 and system>=0:
                value=Fraction(100*(user+system),age)
                cpu.update(value=float(value),status='available',window_ns=age,cpu_delta_ns=user+system,
                           numerator=value.numerator,denominator=value.denominator)
            else:cpu['status']='counter_reset_or_invalid_window'
        value=last.get('physFootprint')
        memory={'value':value if uint(value) and not state['changed'] else None,
                'status':'available' if uint(value) and not state['changed'] else status,
                'unit':'bytes','native_field':'physFootprint','scope':'process',
                'packet_seq':last['packet_seq'],'miniapp_exclusive':False}
        return {'cpu':cpu,'memory':memory,'native_instance':identity,'source':'Sysmon full SDK profile',
                'source_semantics':'source_defined_unverified','changed':state['changed'],
                'ppid':last.get('ppid'),'parentUniqueID':last.get('parentUniqueID')}


def candidate_pool(catalog,measurements,expanded_pids=()):
    main=next((r for r in catalog.rows if r['pid']==catalog.bound_pid),None)
    main_path=main.get('path') if main else None
    app_root=main_path.split('.app/')[0]+'.app/' if main_path and '.app/' in main_path else None
    main_id=measurements.get(str(catalog.bound_pid),{}).get('native_instance',{}).get('uniqueID')
    result=[]
    for row in catalog.rows:
        if not row['selectable']:continue
        pid=row['pid'];native=catalog.raw[row['raw_row_index']];metric=measurements.get(str(pid),{})
        relation=None
        if pid==catalog.bound_pid:relation='bundle_pid_snapshot'
        elif native.get('bundleIdentifier')==catalog.app_id:relation='same_bundle_identifier'
        elif app_root and row.get('path') and row['path'].startswith(app_root):relation='same_bundle_path'
        elif main_id is not None and metric.get('ppid')==catalog.bound_pid and metric.get('parentUniqueID')==main_id:
            relation='Sysmon_parent_instance_match'
        elif (row.get('name') or '').startswith('com.apple.WebKit.'):
            relation='WebKit_candidate_relationship_unknown'
        elif pid in expanded_pids:relation='user_expanded_relationship_unknown'
        if relation:result.append({**row,'candidate_basis':relation})
    if len(result)>128:
        # Keep manual expansions visible even when many WebKit hints fill the UI.
        priority={catalog.bound_pid,*expanded_pids}
        required=[r for r in result if r['pid'] in priority]
        if len(required)>128:raise ValueError('Too many explicit candidate expansions')
        others=[r for r in result if r['pid'] not in priority]
        result=required+others[:128-len(required)]
    return result


def recommend(rows,render_match=None):
    result={'pid':None,'reason':'no_reliable_short_window_cpu','cpu_leader_pid':None,'memory_leader_pid':None,
            'owner_certified':False,'scope':'displayed_candidate_set_only'}
    memory=[r for r in rows if r['memory'].get('status')=='available']
    if memory:
        top=max(r['memory']['value'] for r in memory);leaders=[r for r in memory if r['memory']['value']==top]
        if len(leaders)==1:result['memory_leader_pid']=leaders[0]['pid']
    if render_match and render_match.get('source_ref') and render_match.get('native_pid_binding') is True:
        hit=next((r for r in rows if r['pid']==render_match.get('pid')),None)
        if hit:result.update(pid=hit['pid'],reason='recorded_render_object_PID_match',render_evidence=render_match)
    cpu=[r for r in rows if r['cpu'].get('status')=='available' and r['cpu']['value']>0]
    if cpu:
        def rank(row):return Fraction(row['cpu']['numerator'],row['cpu']['denominator'])
        best=max(rank(r) for r in cpu);tied=[r for r in cpu if rank(r)==best]
        winner=tied[0] if len(tied)==1 else None
        if winner is None:
            available=[r for r in tied if r['memory'].get('status')=='available']
            if available:
                top=max(r['memory']['value'] for r in available);mem_tied=[r for r in available if r['memory']['value']==top]
                if len(mem_tied)==1:winner=mem_tied[0]
        if winner:
            result['cpu_leader_pid']=winner['pid']
            if result['pid'] is None:result.update(pid=winner['pid'],reason='short_window_cpu_delta' if len(tied)==1 else 'cpu_tie_memory_reference')
    result['CPU_memory_leaders_differ']=bool(result['cpu_leader_pid'] and result['memory_leader_pid'] and result['cpu_leader_pid']!=result['memory_leader_pid'])
    return result


def build_result(catalog,measurements,*,phase,expanded_pids=(),render_match=None,now_ns=None):
    now_ns=time.monotonic_ns() if now_ns is None else now_ns
    rows=candidate_pool(catalog,measurements,expanded_pids)
    for row in rows:
        metrics=measurements.get(str(row['pid']),{})
        row['cpu']=metrics.get('cpu',row['cpu']);row['memory']=metrics.get('memory',row['memory'])
        raw=catalog.raw[row['raw_row_index']]
        identity=discovery_instance(raw)
        row['selection']={'schema':'ios-selected-process-v1','pid':row['pid'],'name':row['name'],'path':row['path'],
            'app_id':catalog.app_id,'snapshot_id':catalog.snapshot,'discovery_ref':catalog.ref,
            'discovery_instance':identity,'discovery_identity_hash':digest(identity) if identity else None,
            'Sysmon_instance':metrics.get('native_instance',{}),'prepared_monotonic_ns':now_ns,
            'process_change_observed':metrics.get('changed',False),
            'expires_monotonic_ns':now_ns+30_000_000_000,'preparation_finished':phase.get('finished') is True}
    if render_match and render_match.get('snapshot_id')!=catalog.snapshot:render_match=None
    rec=recommend(rows,render_match)
    if phase.get('status')=='failed':rec.update(pid=None,reason='preparation_failed_no_strong_recommendation')
    for row in rows:
        row.update(recommended=row['pid']==rec['pid'],cpu_delta_pct=row['cpu'].get('value'),
                   phys_footprint_bytes=row['memory'].get('value'))
    detail='未取得可靠短窗CPU活动度；可手动选择。'
    if rec['pid']:
        detail='推荐PID '+str(rec['pid'])+'：'+('已有图形对象PID引用。' if rec['reason']=='recorded_render_object_PID_match' else '短窗CPU活动度优先，内存仅作参考。')
    if rec['CPU_memory_leaders_differ']:detail+=' CPU活跃候选PID '+str(rec['cpu_leader_pid'])+'；物理内存最高PID '+str(rec['memory_leader_pid'])+'，二者不同。'
    return {'ok':True,'candidates':rows,'recommended_pid':rec['pid'],'recommendation':rec,'recommend_detail':detail,
        'presentation':{'title':'选择微信进程或图形对象','summary':detail,'notice':'推荐不代表小游戏归属已确认；可改选。CPU/内存仅为准备阶段短窗。',
            'candidates':{str(r['pid']):{'label':str(r['name'] or '未知名称')+' · pid '+str(r['pid']),
                'detail':'CPU短窗 '+(str(round(r['cpu']['value'],2))+'%' if r['cpu'].get('value') is not None else '未取得')+
                    ' · 物理内存 '+(str(round(r['memory']['value']/1024**2,1))+' MiB' if r['memory'].get('value') is not None else '未取得')+
                    (' · 关系待确认' if r['relationship_to_bundle']=='unknown' else '')} for r in rows}},
        'capture_route':'ios_activity_single_source','phase':phase,'manual_selection_allowed':True,
        'snapshot_id':catalog.snapshot,'catalog_directory':catalog.ref.get('directory'),
        'prepared_monotonic_ns':now_ns,'expires_monotonic_ns':now_ns+30_000_000_000,
        'catalog_total':len(catalog.rows),'measurements':measurements,'capture_requires_new_owned_dvt':True,
        'CPU_memory_are_continuous_FPS_metrics':False}


def preparation_page(report,*,query='',cursor=None,page_size=25):
    """Search the full snapshot without another per-PID observation."""
    catalog=ProcessCatalog.from_discovery(report['catalog_directory'])
    if catalog.snapshot!=report['snapshot_id']:raise ValueError('Preparation snapshot changed')
    page=catalog.page(query=query,cursor=cursor,page_size=page_size)
    for row in page['rows']:
        metrics=report['measurements'].get(str(row['pid']),{})
        row['cpu']=metrics.get('cpu',row['cpu']);row['memory']=metrics.get('memory',row['memory'])
        row['recommended']=row['pid']==report['recommended_pid']
    return page


def select_prepared(report,pid):
    catalog=ProcessCatalog.from_discovery(report['catalog_directory'])
    if catalog.snapshot!=report['snapshot_id']:raise ValueError('Preparation snapshot changed')
    row=catalog.select([pid])[0]
    native=catalog.raw[row['raw_row_index']];identity=discovery_instance(native)
    row['observation']=report['measurements'].get(str(pid),{'cpu':{'value':None,'status':'not_acquired'},'memory':{'value':None,'status':'not_acquired'}})
    row['selection']={'schema':'ios-selected-process-v1','pid':pid,'name':row['name'],'path':row['path'],
        'app_id':catalog.app_id,'snapshot_id':catalog.snapshot,'discovery_ref':catalog.ref,
        'discovery_instance':identity,'discovery_identity_hash':digest(identity) if identity else None,
        'Sysmon_instance':row['observation'].get('native_instance',{}),'prepared_monotonic_ns':report['prepared_monotonic_ns'],
        'process_change_observed':row['observation'].get('changed',False),
        'expires_monotonic_ns':report['expires_monotonic_ns'],'preparation_finished':report['phase'].get('finished') is True}
    return row


def validate_selection(selection,fresh_catalog,*,now_ns=None):
    now_ns=time.monotonic_ns() if now_ns is None else now_ns
    if selection.get('schema')!='ios-selected-process-v1' or selection.get('preparation_finished') is not True:
        raise ValueError('Preparation not finished')
    if selection.get('process_change_observed'):raise ValueError('Process restart observed; explicitly reprobe')
    if not selection['prepared_monotonic_ns']<=now_ns<selection['expires_monotonic_ns']:raise ValueError('Selection expired; explicitly reprobe')
    if fresh_catalog.app_id!=selection['app_id']:raise ValueError('Application changed')
    current=fresh_catalog.select([selection['pid']])[0]
    raw=fresh_catalog.raw[current['raw_row_index']];identity=discovery_instance(raw)
    if current['name']!=selection['name'] or current['path']!=selection['path']:raise ValueError('Process changed; no silent reselection')
    if selection.get('discovery_identity_hash') and digest(identity)!=selection['discovery_identity_hash']:
        raise ValueError('PID reused/restarted; explicitly reprobe')
    return {'pid':current['pid'],'name':current['name'],'path':current['path'],
            'instance_status':'matched_discovery_fields' if identity else 'snapshot_only_unknown',
            'selection':selection,'fresh_snapshot_id':fresh_catalog.snapshot}


async def prepare_targets_owned(dvt,sdk,output,*,app_id='com.tencent.xin',expanded_pids=(),stop_event=None):
    """One automatic <=4s/3-process-snapshot full Sysmon window for all candidates.

    Outer preparation worker must close DVT/RSD/USB before FPS worker starts.
    Uses the EXISTING sdk_standard_paced_bounded capacity, not minimal/full mix.
    """
    if getattr(dvt,'_ios_target_preparation',False) or getattr(dvt,'_perfcollect_app_sync_active',False):raise ValueError('Owned DVT already busy')
    dvt._ios_target_preparation=True
    root=Path(output);root.mkdir(exist_ok=False)
    phase={'status':'starting','finished':False,'profile':BOUNDED_PROFILE,'duration_limit_s':4,'process_snapshots_limit':3,
        'raw_byte_limit':4*1024**2,'packet_limit':16,'report_byte_limit':2*1024**2,'remote_cleanup':'unknown'}
    collector=ShortWindow();session=audit=raw=None;packet_refs=[];catalog=None
    previous=sdk.budget.capacity
    async def accept(kind,payload,*,measure):
        if raw.count>=16:raise ValueError('Preparation packet limit')
        packet=_decode_packet(kind,payload)
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        encoded,omissions=encode_native(packet,sequence_types=(list,tuple,NSMutableArray),max_nodes=200000)
        entry={'kind':kind,'host_monotonic_ns':time.monotonic_ns(),'decoded_packet':encoded,'omissions':omissions}
        if kind=='data':entry['original_DATA']=encode_native(payload,max_nodes=200000)[0]
        ref=raw.append(entry);packet_refs.append(ref)
        sdk.budget.mark_durable_progress()
        if omissions:raise ValueError('Unsupported native packet type')
        if measure:
            for row in _rows(packet):collector.accept(row,phase['process_attributes'],raw.count)
    try:
        async with asyncio.timeout(20):
            found=await discover_owned(dvt,root/'discovery',app_id=app_id)
            catalog=ProcessCatalog.from_discovery(root/'discovery')
            borrowed=BorrowedDvt(dvt)
            sdk.configure_capacity(BOUNDED_PROFILE)
            audit=StartupAudit(borrowed.dtx)
            raw=Ledger(root,'preparation-sysmon.jsonl',4*1024**2,4*1024**2)
            tap=await asyncio.wait_for(sdk.budget.guard(sdk.standard_sysmon(borrowed,1000)),4)
            attrs=schema_names(tap._config['procAttrs'],'process')
            if not {'pid','physFootprint'}<=set(attrs):raise ValueError('Required process schema missing')
            standard_tap_schema(tap,attrs,1000)
            tap._config={**tap._config,'ur':1000}
            standard_tap_schema(tap,attrs,1000,update_rate_ms=1000)
            phase.update(process_attributes=attrs,system_attributes=tap._config['sysAttrs'],tap_config=tap._config)
            session=activity._make_sdk_session(borrowed,activity.Limits(),python_parser=False);session.tap=tap
            await asyncio.wait_for(sdk.budget.guard(session.start()),4)
            deadline=time.monotonic()+4
            while time.monotonic()<deadline and collector.samples<3 and not (stop_event and stop_event.is_set()):
                try:kind,payload=await asyncio.wait_for(sdk.budget.guard(session.read()),.1)
                except TimeoutError:continue
                await accept(kind,payload,measure=True)
            phase['status']='stopped' if stop_event and stop_event.is_set() else 'completed'
    except Exception as exc:phase.update(status='failed',error=error(exc))
    finally:
        if session is not None:
            closing=asyncio.create_task(asyncio.wait_for(session.close(),2))
            try:
                while not closing.done() or session.has_stop_tail_pending():
                    try:kind,payload=await asyncio.wait_for(session.read(),.02)
                    except TimeoutError:continue
                    except Exception as exc:
                        if isinstance(exc,EOFError) or type(exc).__name__ in ('QueueShutDown','QueueShutDownError'):await closing;break
                        raise
                    await accept(kind,payload,measure=False)
                await closing
            except Exception as exc:phase.update(status='failed',close_error=error(exc))
            finally:
                if not closing.done():closing.cancel()
                await asyncio.gather(closing,return_exceptions=True)
                session.cleanup_observers()
                phase['termination']={'integrity':session.stop_integrity,'events':session.stop_trace,'source_error':session.source_error}
                if session.source_error:phase['status']='failed'
        if audit is not None:phase['startup_audit']=audit.close()
        if raw is not None:phase.update(confirmed_raw_packets=raw.count,confirmed_raw_bytes=raw.offset);raw.close()
        sdk.budget.capacity=previous;configure_dtx_capacity(sdk.dtx_bindings,sdk.budget)
        phase.update(finished=True,finished_host_monotonic_ns=time.monotonic_ns(),process_samples=collector.samples,
                     packet_refs=packet_refs,outer_owner_cleanup_required=True)
        del dvt._ios_target_preparation
    if catalog is None:raise ValueError('Discovery failed; no fabricated candidate list')
    measurements={str(pid):collector.metrics(pid) for pid in collector.states}
    result=build_result(catalog,measurements,phase=phase,expanded_pids=expanded_pids)
    with (root/'preparation-result.json').open('xb') as stream:
        stream.write(json_bytes(result,2*1024**2));stream.flush()
        import os
        os.fsync(stream.fileno())
    return result


async def capture_selected_frames_owned(dvt,config,selection,*,emit,preparation_owner_closed,stop_event=None,sdk=None,
    receive_audit=None,diagnostic_duration_s=None):
    """Fresh binding check, then C+Activity only. Caller owns a fresh FPS DVT."""
    call_started=time.perf_counter_ns()
    if preparation_owner_closed is not True:raise ValueError('Preparation worker/resources must finish cleanup before FPS')
    if getattr(dvt,'_ios_target_preparation',False):raise ValueError('Sysmon preparation is still active')
    if (receive_audit is not None or diagnostic_duration_s is not None) and config.get('profile')!='long_180s':
        raise ValueError('Receive audit is an explicit continuous-source diagnostic only')
    if diagnostic_duration_s is not None and receive_audit is None:raise ValueError('Diagnostic duration requires explicit ReceiveAudit')
    if diagnostic_duration_s is not None and (type(diagnostic_duration_s) not in (int,float) or not 20<=diagnostic_duration_s<=30):
        raise ValueError('Diagnostic duration must be 20..30 seconds')
    from .app_sync_diagnostic import FrameProjection,Projector
    if config.get('profile')=='continuous_metrics_v1':
        # Select the finite topology before discovery creates any metadata
        # channels, not just after the measurement adapters have started.
        from .continuous_contract import validate_request
        validate_request({key:config[key] for key in ('profile','continuous')})
        if sdk is None:raise ValueError('Continuous metrics requires the caller-owned SDK budget')
        sdk.budget.select_transport_profile('continuous_metrics_v1')
    root=Path(config['output']);root.mkdir(exist_ok=False)
    await discover_owned(dvt,root/'selection-check',app_id=selection['app_id'])
    fresh=ProcessCatalog.from_discovery(root/'selection-check')
    checked=validate_selection(selection,fresh)
    if config.get('profile')=='continuous_metrics_v1':
        if sdk is None:raise ValueError('Continuous metrics requires the caller-owned SDK budget')
        if receive_audit is not None or diagnostic_duration_s is not None:
            raise ValueError('Legacy receive diagnostic is separate from the continuous request contract')
        from .continuous_capture import run_continuous_metrics_owned
        validator=OwnedSelectionValidator(dvt,selection)
        try:
            result=await run_continuous_metrics_owned(dvt,sdk,{**config,'pid':checked['pid'],'output':str(root/'continuous'),
                '_startup_started_host_perf_ns':call_started},
                emit=emit,validate_target=validator,stop_event=stop_event)
            return {'continuous':result,'selected_process':checked}
        finally:await validator.close()
    if config.get('profile')=='long_180s':
        if sdk is None:raise ValueError('long_180s requires the caller-owned SDK budget instance')
        from .activity_long_capture import run_long_180s_owned
        validator=OwnedSelectionValidator(dvt,selection)
        try:
            kwargs={'emit':emit,'validate_target':validator,'stop_event':stop_event,'receive_audit':receive_audit}
            capture_config={**config,'pid':checked['pid'],'output':str(root/'activity-long')}
            diagnostic=None
            if diagnostic_duration_s is not None:
                from .activity_long_capture import run_receive_diagnostic_owned
                diagnostic=await run_receive_diagnostic_owned(dvt,sdk,capture_config,**kwargs,duration_s=diagnostic_duration_s)
                manifest=diagnostic['capture']
            else:manifest=await run_long_180s_owned(dvt,sdk,capture_config,**kwargs)
            result={'activity':manifest,'frames':manifest.get('durability'),'selected_process':checked,
                'Sysmon_active_during_FPS':False}
            if diagnostic is not None:result['receive_diagnostic']=diagnostic
            return result
        finally:await validator.close()
    sink=Projector(root,'frames',emit);projector=FrameProjection(sink,checked['pid'],candidate={'discovery_ref':fresh.ref})
    try:
        manifest=await activity.run_capture({**config,'pid':checked['pid'],'output':str(root/'activity'),
            'derivation_backend':'native-frames-v1'},emit=projector.accept,stop_event=stop_event,owned_provider=BorrowedDvt(dvt))
        return {'activity':manifest,'frames':sink.state(),'selected_process':checked,'Sysmon_active_during_FPS':False}
    finally:sink.ledger.close()


class OwnedSelectionValidator:
    """Reuse one metadata channel; token TTL checked only before capture starts."""
    def __init__(self,dvt,selection):
        from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
        self.info=DeviceInfo(BorrowedDvt(dvt));self.selection=selection;self.started=False
        self.stage_worker=None;self.reply_hook=None

    def set_stage_worker(self,worker,timings):
        self.stage_worker=worker

    def _offload_reply_decode(self):
        if self.stage_worker is None or self.reply_hook is not None:return
        import types
        from pymobiledevice3.dtx.message import DTXMessageType
        channel=self.info.service._channel
        original=channel._unwrap_reply
        async def unwrap(msg_id,context):
            reply=await channel._connection._wait_for_reply(msg_id)
            if reply.type in (DTXMessageType.OBJECT,DTXMessageType.ERROR):
                # The SDK property caches both success and failure. Only the
                # lazy decode moves threads; correlation stays on its loop.
                await self.stage_worker.run(lambda:reply.payload)
            async def cached_reply(request_id):
                if request_id!=msg_id:raise ValueError('Metadata reply correlation changed')
                return reply
            proxy=types.SimpleNamespace(code=channel.code,
                _connection=types.SimpleNamespace(_wait_for_reply=cached_reply))
            return await original.__func__(proxy,msg_id,context)
        channel._unwrap_reply=unwrap
        self.reply_hook=(channel,original)

    async def __call__(self):
        from .app_sync_diagnostic import encode_sdk
        from .fps_candidates import decode_snapshot
        if not self.started and not self.selection['prepared_monotonic_ns']<=time.monotonic_ns()<self.selection['expires_monotonic_ns']:
            raise ValueError('Selection expired before capture start')
        await self.info.connect()
        self._offload_reply_decode()
        rows=await self.info.service.running_processes()
        if not isinstance(rows,list) or len(rows)>4096:raise ValueError('Invalid process liveness snapshot')
        hits=[r for r in rows if type(r) is dict and r.get('pid')==self.selection['pid']]
        if len(hits)!=1:raise ValueError('Selected PID missing/ambiguous')
        row=hits[0];fields=process_fields(row)
        identity=decode_snapshot(encode_sdk(discovery_instance(row)))
        key=digest(identity) if identity else None
        if fields['name']!=self.selection['name'] or fields['path']!=self.selection['path'] or (self.selection.get('discovery_identity_hash') and key!=self.selection['discovery_identity_hash']):
            raise ValueError('Selected process instance changed')
        self.started=True
        return {'pid':self.selection['pid'],'instance_key':key,'instance_status':'observed_fields' if identity else 'unknown',
                'source':'DeviceInfo.runningProcesses','snapshot_only':True,'native_selected_row':encode_sdk(row)}

    async def close(self):
        if self.reply_hook is not None:
            channel,original=self.reply_hook;channel._unwrap_reply=original;self.reply_hook=None
        await self.info.close()
