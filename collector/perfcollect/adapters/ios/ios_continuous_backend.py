"""Public bridge for the owned, segmented iOS multi-source worker."""
import copy
import logging
import os
import threading

from perfcollect.adapters.ios.ios_backend import IOSBackend, run_worker, verify_sources
from perfcollect.adapters.ios.ios_continuous_contract import (
    MANUAL_END_CONDITION, PROFILE, SIDECAR_POINT_LIMITS, parent_deadline_seconds, validate_request,
)
from platform_capture import CONTRACT
from perfcollect.adapters.ios.ios_warmup import IOSWarmupLease

MANUAL_PROFILE = 'manual'
MANUAL_CAPACITY_SCALE = 6  # Existing highest archive/count budget, independent of elapsed time.
PROFILES = {PROFILE:180, PROFILE+'_60s':60, PROFILE+'_10m':600, PROFILE+'_30m':1800, PROFILE+'_60m':3600}
NOTICE = ('持续多指标：CoreProfile FPS、Jank、BigJank、Stutter、CPU、进程内存、进程上下行速率；'
          '另列设备GPU。有效观测逐点交付，缺数说明原因，不补零。'
          '四项帧指标采用系统图形事件口径，普通App与微信小游戏共用；不声明小游戏独占或实际呈现归属。CPU/内存归所选进程。'
          '手机开销和30/60分钟真机稳定性尚未验收。')


def request_for(session_id,duration=None,*,raw_retention_bytes=None,delivery_encoding=None,coreprofile=False):
    manual = duration is None
    if not manual and (type(duration) is not int or duration <= 0):
        raise ValueError('duration_s must be a positive integer')
    scale = MANUAL_CAPACITY_SCALE if manual else max(1, (duration + 599) // 600)
    request={'profile':PROFILE,'continuous':{
        'schema_version':1,'run_id':session_id,'mode':'capture','duration_s':duration,
        'startup_timeout_s':60,'stop_grace_s':5,'derive_grace_s':10,
        'finalize_grace_s':10,'parent_reap_grace_s':5,
        'sources':{s:{'enabled':True,'required':s in ('app_frames','sysmon'),
                      'interval_ms':None if s=='app_frames' else 1000}
                   for s in ('app_frames','sysmon','network','graphics')},
        'storage':{'max_archive_bytes':max(2,scale*3)*1024**3,'max_data_bytes':scale*2*1024**3,
            'min_free_bytes':2*1024**3,'finalization_reserve_bytes':16*1024**2,
            'segment_max_data_bytes':64*1024**2,'segment_max_messages':4096,
            'segment_target_duration_s':60,'max_segments':512*scale},
        'limits':{'max_source_messages':500000*scale,'max_wire_bytes':scale*3*1024**3,
            'max_wire_fragments':1000000*scale,'max_selected_rows':200000*scale,
            'max_native_event_rows':200000*scale,'max_windows':20000*scale,'max_points':30000*scale},
        'freshness':{'warn_observation_to_ack_s':2,'max_observation_to_ack_s':5,
            'max_oldest_pending_age_s':5,'max_backlog_data_bytes':64*1024**2,'violation_grace_s':1}}}
    if manual:
        request['continuous'].update(stop_policy='manual',end_condition=MANUAL_END_CONDITION,progress_timeout_s=15)
    if raw_retention_bytes is not None:
        request['continuous'].update(schema_version=2,raw_retention_bytes=raw_retention_bytes)
    if delivery_encoding is not None:
        request['continuous']['delivery_encoding']=delivery_encoding
    if coreprofile:
        request['continuous']['frame_source']='coreprofile_system_graphics'
        request['continuous']['sources']['app_frames']['required']=False
    return validate_request(request)


class IOSContinuousBackend(IOSBackend):
    event_capacity_profile = PROFILE
    supports_process_selection = False

    def __init__(self, adapter=None, *, continuous_worker=None, capture_profile=None,
                 recording_mode=None, production=False, environment_checker=None):
        self._recording_mode=recording_mode or os.environ.get('PERFCOLLECT_IOS_RECORDING_MODE','compact')
        if self._recording_mode not in ('compact','diagnostic'):
            raise ValueError('invalid iOS recording mode')
        requested=capture_profile if capture_profile is not None else os.environ.get('PERFCOLLECT_IOS_CAPTURE_PROFILE',MANUAL_PROFILE)
        self._continuous_worker=continuous_worker or run_worker
        self._warmup_lock = threading.Lock()
        self._warmup = None
        self._capture_active = False
        self.set_capture_profile(requested)
        super().__init__(adapter,production=production,environment_checker=environment_checker)

    def warmup(self, serial, connection_type=None):
        """Open the selected device's DVT route while the user selects a target."""
        if not isinstance(serial, str) or not serial or len(serial) > 1024 or any(c.isspace() for c in serial):
            raise ValueError('Explicit iOS device ID required')
        selected = getattr(self.adapter.transport, 'connection_type', None)
        requested = selected if connection_type is None else connection_type
        with self._warmup_lock:
            previous = self._warmup
            if self._capture_active:
                return {'status': 'busy', 'reason': 'capture_active'}
            if (self._continuous_worker is not run_worker or self.execution != 'device_capture'
                    or requested != selected or selected not in ('USB', 'RemotePairing')):
                if previous is not None:
                    previous.cancel()
                return {'status': 'unavailable', 'serial': serial, 'connection_type': requested, 'reason': 'unsupported_route'}
            endpoint = (self.adapter.transport.runner.request_options['remote_pairing_endpoint']
                        if selected == 'RemotePairing' else None)
            if previous is not None:
                status = previous.status()
                if previous.serial == serial and previous.endpoint == endpoint and previous.reusable(status):
                    return status
                previous.cancel()
            self._warmup = IOSWarmupLease(self._ios_source, serial, self._check_environment, previous,
                                          endpoint=endpoint)
            return self._warmup.status()

    def warmup_status(self):
        with self._warmup_lock:
            if self._warmup is not None:
                return self._warmup.status()
            return {'status': 'busy' if self._capture_active else 'idle'}

    def close_warmup(self):
        with self._warmup_lock:
            lease = self._warmup
            if lease is None:
                return {'status': 'idle'}
            lease.cancel()
        lease.close()
        with self._warmup_lock:
            if self._warmup is lease:
                self._warmup = None
        return lease.status()

    def reset(self):
        self.close_warmup()
        super().reset()

    def prepare(self, serial):
        connection = getattr(self.adapter.transport, 'connection_type', None)
        with self._warmup_lock:
            lease = self._warmup
            if lease is not None and (lease.serial != serial or connection != 'USB'):
                lease.cancel()
            else:
                lease = None
        if lease is not None:
            lease.close()
        if connection != 'RemotePairing' or self._continuous_worker is not run_worker or self.execution != 'device_capture':
            return super().prepare(serial)
        # Device selection already fixed the UDID and endpoint. Open the existing
        # capture lease alongside the catalog request; subscriptions begin on Start.
        self.warmup(serial)
        try:
            return super().prepare(serial)
        except BaseException:
            self.close_warmup()
            raise

    def _revalidate_owned_connection(self, serial, connection_type):
        with self._warmup_lock:
            lease = self._warmup
        return bool(connection_type == 'USB' and lease is not None and lease.serial == serial and lease.probe())

    def prepare_ordinary_capture(self, serial, stop):
        # The production worker verifies the selected UDID and paired route on
        # the DVT connection it actually uses, before accepting any target.
        # A separate short-lived SDK connection here can time out on its own.
        device = self._device_info.get(serial, {}).get('metadata') or {}
        connection = getattr(self.adapter.transport, 'connection_type', None)
        expected = {'USB': 'usb', 'RemotePairing': 'remote_pairing'}.get(connection)
        if (self._continuous_worker is run_worker and self.execution == 'device_capture'
                and expected and device.get('device_id') == serial and device.get('transport') == expected):
            return self.collect
        self.revalidate_connection(serial)
        return self.collect

    def _run_continuous(self, serial, package, folder, stop, **callbacks):
        with self._warmup_lock:
            if self._capture_active:
                raise RuntimeError('iOS continuous worker already owns a capture')
            self._capture_active = True
            lease, self._warmup = self._warmup, None
        try:
            connection_type = getattr(self.adapter.transport, 'connection_type', None)
            if lease is not None:
                if lease.serial != serial or connection_type != lease.connection_type:
                    lease.close()
                elif self._continuous_worker is run_worker:
                    callbacks['warmup'] = lease
            if self._continuous_worker is run_worker:
                callbacks['connection_type'] = 'USB' if connection_type is None else connection_type
                if connection_type == 'RemotePairing':
                    callbacks['remote_pairing_endpoint'] = self.adapter.transport.runner.request_options['remote_pairing_endpoint']
            if serial in self._device_info:
                network = self._device_info[serial].get('network_state') or {}
                # A negative Wi-Fi snapshot alone does not identify cellular.
                # Keep the existing one-shot confirmation for this specific USB case.
                if connection_type != 'USB' or network.get('state') not in ('wifi_not_associated', 'wifi_link_inactive'):
                    callbacks['on_network_state']=None
            return self._continuous_worker(self._ios_source, serial, package, folder, stop, **callbacks)
        finally:
            try:
                if lease is not None:
                    lease.close()
            finally:
                with self._warmup_lock:
                    self._capture_active = False

    @property
    def capture_profile_id(self):
        return self._continuous_profile

    def _check_environment(self,refresh=False):
        super()._check_environment(refresh=refresh)
        if self._continuous_worker is run_worker:
            try:verify_sources(self._ios_source)
            except (OSError,ValueError) as exc:
                raise ValueError('iOS采集组件版本尚未完成公共接线，请更新接线并重启公共启动器：'+str(exc)) from exc

    @property
    def capture_profiles(self):
        if self._continuous_profile == MANUAL_PROFILE:
            return []
        return [{'id':name,'label':str(seconds//60)+'分钟'} for name,seconds in PROFILES.items()]

    def set_capture_profile(self,profile):
        if not isinstance(profile,str) or (profile != MANUAL_PROFILE and profile not in PROFILES):
            raise ValueError('不支持的 iOS 持续采集方案')
        seconds=PROFILES.get(profile)
        self._continuous_request=None
        self._continuous_profile=profile
        self.default_capture_window={'rounds':request_for('planning',seconds)['continuous']['limits']['max_points'],
            'duration_s':seconds,'timeout_s':seconds,'mode':'manual' if seconds is None else 'duration',
            'metrics':['CoreProfile FPS','Jank','BigJank','Stutter','进程CPU','进程内存',
                       '进程线程数','进程磁盘读写速率','整机CPU','进程上下行 KB/s','设备GPU'],
            'start_label':'▶ 开始采集'}
        if seconds is None:
            self.default_capture_window['stop_policy']='manual'
        self.capture_notice=NOTICE

    def capture_request_for_session(self,session_id):
        self._continuous_request=request_for(session_id,PROFILES.get(self._continuous_profile),
            raw_retention_bytes=4<<20 if self._recording_mode=='compact' else None,
            delivery_encoding='projection_ref_v1' if self._recording_mode=='compact' else None,coreprofile=True)
        return copy.deepcopy(self._continuous_request)

    def collect(self, session_id, serial, package, emit, stop):
        from perfcollect.adapters.ios.ios_continuous_evidence import archive_format,seal_archive,pack_completed_segments
        request=self._continuous_request
        if request is None:request=self.capture_request_for_session(session_id)
        if request['continuous']['run_id']!=session_id:raise ValueError('continuous session request changed')
        folder=self._capture_path.parent/'ios-continuous'
        sequence=count=0;receipt={};failure=None;bound_target={}
        def send(kind,payload):
            nonlocal sequence
            ack=emit({'contract_version':CONTRACT,'session_id':session_id,'platform':'ios',
                'adapter_id':'perfcollect.ios.continuous','adapter_version':'public-1',
                'event_seq':sequence,'event':kind,'payload':payload})
            if ack.get('durable') is not True:raise ValueError('Public continuous event not durable')
            sequence+=1
        def announce(pid):
            target={'device_id':serial,'app_id':package,'process_id':pid,
                    'target_generation':0,'process_instance':None}
            bound_target.update(target)
            send('session_info',{'public_capture_route':'ios_continuous','public_capture_window':self.default_capture_window,
                'public_notice':NOTICE,'selected_target':target,
                'continuous_request':request,'parent_deadline_s':parent_deadline_seconds(request),
                'public_report_byte_limit':max(16*1024**2,request['continuous']['storage']['max_archive_bytes']//8)})
        def accept_target(event):
            selected=event.get('selected_process') or {}
            pid=selected.get('pid')
            proof=selected.get('selection') or {}
            if (sequence or event.get('format')!='ios-owned-target-v1' or event.get('app_id')!=package or
                    type(pid) is not int or pid<=0 or proof.get('pid')!=pid or proof.get('app_id')!=package or
                    selected.get('instance_status')!='matched_discovery_fields' or
                    proof.get('selection_origin')!='exact_bundle_main_owned_snapshot'):
                raise ValueError('Resolved iOS application identity mismatch')
            announce(pid)
            return True
        def point(value):
            nonlocal count
            if value.get('run_id')!=session_id:raise ValueError('continuous point belongs to another session')
            if not sequence:raise ValueError('continuous point before target acceptance')
            sample=copy.deepcopy(value['sample'])
            send('sample_batch',{'batch_id':str(count),'validation':'passed','samples':[sample],
                'continuous_point':{k:copy.deepcopy(v) for k,v in value.items() if k!='sample'} | {'seq':count}})
            count+=1;return True
        source={}
        owner_stop_reason=None
        sidecar_availability={}
        manual=request['continuous'].get('stop_policy') == 'manual'
        def sidecar_point(name, observation):
            count=SIDECAR_POINT_LIMITS[name]
            if manual and observation['point_seq']+1 == count:
                status={'source':name,'availability':'unavailable','reason':'point_limit','point_count':count}
                send('diagnostic',{'kind':'ios_sidecar_status_v1',**status})
                sidecar_availability[name]=status
        def network_state(observation):
            from perfcollect.adapters.ios.ios_network_state import KIND
            if not bound_target:raise ValueError('Network state before target binding')
            send('diagnostic',{'kind':KIND,'observation':copy.deepcopy(observation)})
            sidecar_point('network_state',observation)
            return True
        def temperature(observation):
            from perfcollect.adapters.ios.ios_temperature import project, KIND
            if not bound_target:raise ValueError('Temperature before target binding')
            sample=project(observation,session_id,bound_target)
            send('diagnostic',{'kind':KIND,'observation':observation,'samples':[sample]})
            sidecar_point('temperature',observation)
            return True
        try:
            receipt=self._run_continuous(serial,package,folder,stop,
                on_point=point,continuous_request=request,on_selected=accept_target,
                on_temperature=temperature,on_network_state=network_state)
            source=receipt.get('result',{}).get('continuous') or {}
            if manual and source.get('stop_reason') == 'duration_elapsed':
                failure='手动停止采集意外以时长到期结束'
            error=source.get('error')
            if error:
                failure=' · '.join(str(error[k]) for k in ('code','stage','reason') if error.get(k))
                origin=error.get('transport_origin') or {}
                if origin.get('channel_role'):
                    failure+=' · 消息来源：'+str(origin['channel_role'])+'，观察位置：'+str(error.get('observer_stage') or error.get('stage'))
            failure=failure or receipt.get('public_owner_error')
            delivery=source.get('delivery') or {}
            if source.get('status') not in ('completed','stopped','degraded'):
                failure=failure or '持续多源采集未正常完成'
            if any(delivery.get(k)!=count for k in ('confirmed_points','observed_ACKs','locally_confirmed_ACKs')):
                failure=failure or '公共落盘与来源投递/ACK计数不一致'
            if source.get('unsettled_io_requires_parent_reap'):
                failure=failure or '持续源仍有未结束IO任务'
            states=source.get('sources') or {}
            if set(states)!=set(request['continuous']['sources']):failure=failure or '持续来源状态不完整'
            for name,state in states.items():
                if name not in request['continuous']['sources']:
                    failure=failure or '持续来源身份未知：'+name
                    continue
                if state.get('source_messages_received')!=state.get('source_messages_archived') or state.get('source_messages_archived')!=state.get('source_messages_fully_derived'):
                    failure=failure or '持续来源接收/归档/派生未对齐'
                if request['continuous']['sources'][name]['required'] and state.get('status')!='stopped':
                    failure=failure or '必需来源未正常停止：'+name
                if state.get('status')=='stopped':
                    if (state.get('tail_integrity') or {}).get('status')!='confirmed_drained':
                        failure=failure or '来源尾部完整性未确认：'+name
                    handoff=state.get('read_handoff') or {}
                    if (handoff.get('closed') is not True or handoff.get('unsettled') or handoff.get('retained_result') is not None or
                            handoff.get('delivery_failure') or handoff.get('maximum_read_tasks')!=1):
                        failure=failure or '来源停止仍有未确认读取结果：'+name
                    termination=state.get('termination') or {}
                    if name in ('app_frames','sysmon'):
                        integrity=termination.get('integrity') or {}
                        if integrity.get('status')!='local_cancel_reply_and_queues_drained':
                            failure=failure or '来源停止队列未确认排空：'+name
                        if name=='sysmon' and (integrity.get('source_stop_reply_required') is not True or
                                               integrity.get('source_stop_reply_observed') is not True):
                            failure=failure or 'Sysmon 未确认来源停止回执'
                    else:
                        queues=termination.get('queues') or {}
                        if (termination.get('closed') is not True or termination.get('cancel_reply_observed') is not True or
                                queues.get('channel_qsize')!=0 or queues.get('payload_pending')!=0 or
                                queues.get('serial_handler_active') is not False):
                            failure=failure or '服务来源停止未完整确认：'+name
                    if termination.get('source_error'):failure=failure or '来源报告停止异常：'+name
            core=source.get('coreprofile_graphics')
            if (not isinstance(core,dict) or core.get('source')!='CoreProfile.KDebug.0x31800318' or
                    core.get('scope')!='system_graphics' or
                    core.get('status') not in ('windows_emitted','unavailable','partial')):
                failure=failure or 'CoreProfile 图形源未完整封口'
            elif core['status']=='partial' and not (
                    source.get('status')=='degraded' and core.get('reason')=='coreprofile_ingress_overflow'
                    and type(core.get('emitted_windows')) is int and core['emitted_windows']>0
                    and type(core.get('missing_points')) is int and core['missing_points']>0):
                failure=failure or 'CoreProfile 图形缺口未完整记录'
            elif core['status']=='unavailable' and not core.get('reason'):
                failure=failure or 'CoreProfile 不可用原因缺失'
            if (source.get('outer_owner_audit') or {}).get('status')!='closed':
                failure=failure or '持续采集外层资源未确认关闭'
        except Exception as exc:
            failure=type(exc).__name__+': '+str(exc)[:1024]
            owner_stop_reason=getattr(exc,'stop_reason',None)
        try:archive=seal_archive(self._capture_path,session_id,folder,request)
        except (OSError,ValueError) as exc:
            archive={'format':archive_format(request),'session_id':session_id,'error':str(exc)[:1024]}
            failure=failure or '持续原文封存失败：'+str(exc)[:1024]
        if not sequence:
            failure=failure or '应用身份未确认'
            send('session_info',{'public_capture_route':'ios_continuous','target_resolution_failed':True})
        stop_reason=owner_stop_reason or receipt.get('public_owner_stop_reason') or source.get('stop_reason') or 'unknown'
        reason=stop_reason
        core=source.get('coreprofile_graphics') or {}
        if core.get('status')=='unavailable':
            reason+=' · FPS/Jank/BigJank/Stutter不可用：'+str(core.get('reason') or 'unknown')[:256]
        elif core.get('status')=='partial':
            reason+=' · 图形源过载，已保留缺口前的有效帧数据'
        status='failed' if failure else 'cancelled' if stop_reason=='user_requested' else 'complete'
        if not failure:
            try:
                pack_completed_segments(folder,request,archive)
            except (ImportError,OSError,ValueError) as exc:
                # Optional storage optimization after the evidence receipt is sealed.
                logging.getLogger(__name__).warning('iOS segment packing skipped: %s',exc)
        if source.get('status')=='degraded':
            unavailable=[name+': '+str(state.get('reason') or '不可用')[:256]
                for name,state in (source.get('sources') or {}).items()
                if state.get('availability')=='unavailable' or state.get('status') in ('unsupported','not_started_identity_unavailable')]
            reason+=' · 部分可选来源不可用'+('（'+'；'.join(unavailable)+'）' if unavailable else '，请查看来源状态')
        if sidecar_availability:
            labels={'temperature':'温度','network_state':'网络状态'}
            reason+=' · '+ '、'.join(labels[name] for name in sidecar_availability)+'达到旁路点数上限，此后缺测'
        send('session_end',{'status':status,'reason':failure or reason,'sample_count':count,'batch_count':count,
            'continuous_archive':archive,'source_summary':receipt,'capability_status':source.get('status'),
            'stop_reason':stop_reason,'sidecar_availability':sidecar_availability})
        return {'status':status,'sample_count':count}
