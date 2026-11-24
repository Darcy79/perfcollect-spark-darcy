"""Exact bundle binding and owned process identity for continuous iOS capture."""
import asyncio
from copy import deepcopy
from pathlib import Path
import time

from . import activity_frame_probe as activity
from .app_sync_diagnostic import BorrowedDvt, discover_owned, json_bytes
from .fps_candidates import ProcessCatalog, process_fields, digest


def discovery_instance(row):
    return {k:row[k] for k in ('uniqueID','startAbsTime','startDate') if row.get(k) is not None}


def discovery_identity_key(row):
    from .app_sync_diagnostic import encode_sdk
    from .fps_candidates import decode_snapshot

    value = discovery_instance(row)
    return digest(decode_snapshot(encode_sdk(value))) if value else None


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


def select_bundle_main(catalog,config):
    """Bind only the exact bundle RPC result in this owned discovery snapshot."""
    app_id=config['app_id']
    if catalog.app_id!=app_id:raise ValueError('Bundle discovery application mismatch')
    pid=catalog.bound_pid
    if type(pid) is not int or not 0<pid<2**31:raise ValueError('Bundle main PID unavailable')
    if config.get('pid') is not None and config['pid']!=pid:
        raise ValueError('Explicit PID conflicts with resolved bundle main PID')
    selected=catalog.select([pid])[0]
    raw=catalog.raw[selected['raw_row_index']]
    for field in ('bundleIdentifier','bundle_id'):
        if raw.get(field) is not None and raw[field]!=app_id:
            raise ValueError('Resolved process bundle identity conflicts')
    identity=discovery_instance(raw)
    if not identity or not selected['name'] or not selected['path']:
        raise ValueError('Bundle main process identity unavailable')
    now=time.monotonic_ns()
    return {'schema':'ios-selected-process-v1','pid':pid,'name':selected['name'],'path':selected['path'],
        'app_id':app_id,'snapshot_id':catalog.snapshot,'discovery_ref':catalog.ref,
        'discovery_instance':identity,'discovery_identity_hash':digest(identity),
        'Sysmon_instance':{},'prepared_monotonic_ns':now,'expires_monotonic_ns':now+30_000_000_000,
        'process_change_observed':False,'preparation_finished':True,
        'selection_origin':'exact_bundle_main_owned_snapshot'}


async def capture_bundle_frames_owned(dvt,config,*,emit,sdk,stop_event=None,
    on_selected=None,on_ready=None,diagnostics_lockdown=None):
    """Resolve the bundle main process and capture on the same owned DVT."""
    call_started=time.perf_counter_ns()
    app_id=config.get('app_id')
    if type(app_id) is not str or not app_id or len(app_id)>255 or any(c.isspace() for c in app_id):
        raise ValueError('Exact bundle identifier required')
    activity.validate_capture({**config,'pid':1 if config.get('pid') is None else config['pid']}, owned=True)
    from .continuous_contract import MANUAL_END_CONDITION,PROFILE,validate_request
    if config.get('profile')!=PROFILE:
        raise ValueError('Bundle main capture requires the continuous profile')
    policy=validate_request({key:config[key] for key in ('profile','continuous')})['continuous']
    if policy.get('end_condition')==MANUAL_END_CONDITION and (
            not callable(on_ready) or not callable(getattr(stop_event,'is_set',None))):
        raise ValueError('Manual capture requires an owned stop event and a ready callback')
    if sdk is None:raise ValueError('Continuous metrics requires the caller-owned SDK budget')
    if getattr(dvt,'_perfcollect_app_sync_active',False):raise ValueError('Owned DVT already busy')
    sdk.budget.select_transport_profile(PROFILE)
    root=Path(config['output']);root.mkdir(exist_ok=False)
    confirmation = None
    network_state_enabled = config.get('network_state_enabled', False)
    if type(network_state_enabled) is not bool:
        raise ValueError('network_state_enabled must be boolean')
    defer_network_confirmation = False
    if app_id == 'com.tencent.xin' and config['transport']['kind'] == 'usb':
        from .wechat_network import requested as wechat_network_requested
        defer_network_confirmation = wechat_network_requested(config)
    if network_state_enabled and not defer_network_confirmation:
        from .network_state_sidecar import DIRECTORY, SessionConfirmation
        client = diagnostics_lockdown if diagnostics_lockdown is not None else getattr(dvt, 'lockdown', None)
        confirmation = SessionConfirmation(config, client, getattr(sdk, 'diagnostics', None), output=root/DIRECTORY)
    try:
        return await _capture_preparing_target(dvt, config, root, app_id, call_started, sdk=sdk,
            emit=emit, stop_event=stop_event, on_selected=on_selected, on_ready=on_ready,
            diagnostics_lockdown=diagnostics_lockdown, confirmation=confirmation)
    finally:
        if confirmation is not None and confirmation.task is not None:
            # An abandoned target has no public binding. Leave a sealed empty
            # sidecar and release the borrowed service before the DVT owner closes.
            confirmation.request_stop()
            await confirmation.finish(asyncio.get_running_loop().time() + 3)


async def _capture_preparing_target(dvt, config, root, app_id, call_started, *, sdk, emit, stop_event,
                                    on_selected, on_ready, diagnostics_lockdown, confirmation):
    selection_timings={}
    selection_started=time.perf_counter_ns()
    await discover_owned(dvt,root/'selection-check',app_id=app_id,timings=selection_timings)
    discovery_finished=time.perf_counter_ns()
    fresh=ProcessCatalog.from_discovery(root/'selection-check')
    selection=select_bundle_main(fresh,config)
    checked=validate_selection(selection,fresh)
    selection_checked=time.perf_counter_ns()
    device_query_keys=('connect_wall_ns','bundle_pid_wall_ns','running_processes_wall_ns')
    (root/'selection-timing.json').write_bytes(json_bytes({
        'discovery_wall_ns':discovery_finished-selection_started,
        'device_queries':{key:selection_timings[key] for key in device_query_keys if key in selection_timings},
        'host_discovery_phases':{key:value for key,value in selection_timings.items() if key not in device_query_keys},
        'catalog_and_identity_check_wall_ns':selection_checked-discovery_finished,
        'owned_selection_entry_host_perf_ns':call_started,
        'discovery_started_host_perf_ns':selection_started,
        'discovery_finished_host_perf_ns':discovery_finished,
        'identity_checked_host_perf_ns':selection_checked,
        'selection_origin':selection['selection_origin'],
        'initial_liveness_snapshot':'same_owned_call_selection_check_once'},64*1024))
    if on_selected is not None:
        accepted=on_selected({'format':'ios-owned-target-v1','app_id':app_id,
            'selected_process':deepcopy(checked)})
        if accepted is not True:raise ValueError('Resolved target was not accepted before source start')
    target_accepted=time.perf_counter_ns() if on_selected is not None else None
    if confirmation is not None:
        confirmation.allow_publication()
    from .continuous_capture import run_continuous_metrics_owned
    validator=OwnedSelectionValidator(dvt,selection,initial_rows=fresh.raw,
        queue_host_pid=(fresh.bound_pid if app_id=='com.tencent.xin'
                        and config.get('wechat_host_queue_sample_enabled') is True
                        and config.get('coreprofile_graphics_enabled') is not True else None))
    try:
        attribution = None
        network_state_enabled = config.get('network_state_enabled',False)
        if app_id == 'com.tencent.xin':
            from .wechat_network import prepare

            async def refresh_instances():
                rows = await validator.snapshot()
                validator.initial_rows = rows
                return rows

            startup_s = config['continuous']['startup_timeout_s']
            remaining = startup_s - (time.perf_counter_ns() - call_started) / 1e9
            client = diagnostics_lockdown if diagnostics_lockdown is not None else getattr(dvt, 'lockdown', None)
            attribution = await prepare(config, checked['pid'], client=client, stop_event=stop_event,
                before=fresh.raw, snapshot=refresh_instances, instance_key=discovery_identity_key,
                accepted=on_selected is not None, startup_remaining=remaining)
            if attribution['status'] == 'probe_close_unconfirmed':
                network_state_enabled = False
        result=await run_continuous_metrics_owned(dvt,sdk,{**config,'pid':checked['pid'],'output':str(root/'continuous'),
            'network_state_enabled':network_state_enabled,'_wechat_network_attribution':attribution,
            '_startup_started_host_perf_ns':call_started,'_target_accepted_host_perf_ns':target_accepted},
            emit=emit,validate_target=validator,stop_event=stop_event,on_ready=on_ready,
            diagnostics_lockdown=diagnostics_lockdown, network_confirmation=confirmation)
        return {'continuous':result,'selected_process':checked}
    finally:
        await validator.close()
        (root/'liveness-timing.json').write_bytes(json_bytes(validator.query_timings,64*1024))


class OwnedSelectionValidator:
    """Reuse one metadata channel; token TTL checked only before capture starts."""
    def __init__(self,dvt,selection,*,initial_rows=None,queue_host_pid=None):
        from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
        self.info=DeviceInfo(BorrowedDvt(dvt));self.selection=selection;self.started=False
        self.initial_rows=initial_rows;self.query_timings=[];self.queue_host_pid=queue_host_pid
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

    async def snapshot(self):
        await self.info.connect()
        self._offload_reply_decode()
        return await self.info.service.running_processes()

    async def __call__(self):
        from .app_sync_diagnostic import encode_sdk
        if not self.started and not self.selection['prepared_monotonic_ns']<=time.monotonic_ns()<self.selection['expires_monotonic_ns']:
            raise ValueError('Selection expired before capture start')
        started=time.perf_counter_ns()
        rows=self.initial_rows;self.initial_rows=None
        reused=rows is not None
        if not reused:
            rows=await self.snapshot()
        if len(self.query_timings)<64:self.query_timings.append({
            'wall_ns':time.perf_counter_ns()-started,'reused_owned_selection_snapshot':reused})
        if not isinstance(rows,list) or len(rows)>4096:raise ValueError('Invalid process liveness snapshot')
        hits=[r for r in rows if type(r) is dict and r.get('pid')==self.selection['pid']]
        if len(hits)!=1:raise ValueError('Selected PID missing/ambiguous')
        row=hits[0];fields=process_fields(row)
        key=discovery_identity_key(row)
        if fields['name']!=self.selection['name'] or fields['path']!=self.selection['path'] or (self.selection.get('discovery_identity_hash') and key!=self.selection['discovery_identity_hash']):
            raise ValueError('Selected process instance changed')
        self.started=True
        result={'pid':self.selection['pid'],'instance_key':key,'instance_status':'observed_fields' if key else 'unknown',
                'source':'DeviceInfo.runningProcesses','snapshot_only':True,'native_selected_row':encode_sdk(row)}
        if self.queue_host_pid is not None:
            from .wechat_queue_reference import roles_from_snapshot
            result['wechat_queue_roles']=roles_from_snapshot(rows,discovery_identity_key,host_pid=self.queue_host_pid)
        return result

    async def close(self):
        if self.reply_hook is not None:
            channel,original=self.reply_hook;channel._unwrap_reply=original;self.reply_hook=None
        await self.info.close()
