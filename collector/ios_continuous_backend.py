"""Public bridge for the owned, segmented iOS multi-source worker."""
import copy
import hashlib
import json
import os
from pathlib import Path

from ios_app_frames import IOSAppFramesBackend, PROFILE as FPS_PROFILE, run_worker
from ios_continuous_contract import PROFILE, parent_deadline_seconds, validate_request
from ios_continuous_pins import PINS
from platform_capture import CONTRACT

PROFILES = {PROFILE:180, PROFILE+'_60s':60, PROFILE+'_10m':600, PROFILE+'_30m':1800, PROFILE+'_60m':3600}
NOTICE = ('持续多指标：进程/对象FPS、CPU、物理内存及细分、磁盘字节、进程累计网络；'
          '另列整屏FPS及设备GPU。有效观测逐点交付，缺数说明原因，不补零。'
          '手机开销和30/60分钟真机稳定性尚未验收。')


def verify_sources(root):
    from ios_app_frames import verify_sources as verify_legacy
    verify_legacy(root)
    for name,digest in PINS.items():
        if hashlib.sha256((root/name).read_bytes()).hexdigest()!=digest:
            raise ValueError('iOS continuous source version mismatch: '+name)


def request_for(session_id,duration):
    # Explicit finite planning envelope, not an assurance about all devices/apps.
    scale=max(1,(duration+599)//600)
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
    return validate_request(request)


class IOSContinuousBackend(IOSAppFramesBackend):
    def __init__(self,*args,continuous_worker=None,**kwargs):
        requested=kwargs.pop('capture_profile',None) or os.environ.get('PERFCOLLECT_IOS_CAPTURE_PROFILE') or PROFILE
        kwargs['capture_profile']=FPS_PROFILE if requested in PROFILES else requested
        super().__init__(*args,**kwargs)
        self._continuous_worker=continuous_worker or run_worker
        self._continuous_request=None
        if requested in PROFILES:self.set_capture_profile(requested)

    @property
    def capture_profile_id(self):
        return self._continuous_profile if self._continuous else self.event_capacity_profile

    def _check_environment(self,refresh=False):
        super()._check_environment(refresh=refresh)
        # Reject an unintegrated runtime during preparation, before discovery,
        # target probing or creating a formal report. The worker repeats this
        # check to catch changes between preparation and process launch.
        if getattr(self,'_continuous',False) and getattr(self,'_continuous_worker',None) is run_worker:
            try:verify_sources(self._fps_source)
            except (OSError,ValueError) as exc:
                raise ValueError('iOS采集组件版本尚未完成公共接线，请更新接线并重启公共启动器：'+str(exc)) from exc

    @property
    def capture_profiles(self):
        return [{'id':name,'label':'持续多指标（'+str(seconds//60)+'分钟）',
                 'start_label':'▶ 开始多指标采集','notice':NOTICE,'process_selection':True}
                for name,seconds in PROFILES.items()]+super().capture_profiles

    def set_capture_profile(self,profile):
        self._continuous=profile in PROFILES
        self._continuous_request=None
        if not self._continuous:return super().set_capture_profile(profile)
        super().set_capture_profile(FPS_PROFILE)
        self._continuous=True;self._continuous_profile=profile
        self.event_capacity_profile=PROFILE
        self.default_capture_window={'rounds':request_for('planning',PROFILES[profile])['continuous']['limits']['max_points'],
            'duration_s':PROFILES[profile],'timeout_s':PROFILES[profile],'mode':'duration',
            'metrics':['进程/对象FPS','进程CPU','物理内存及细分','磁盘字节','进程累计网络','整屏FPS/设备GPU'],
            'start_label':'▶ 开始多指标采集'}
        self.capture_notice=NOTICE

    def capture_request_for_session(self,session_id):
        if not self._continuous:return None
        self._continuous_request=request_for(session_id,PROFILES[self._continuous_profile])
        return copy.deepcopy(self._continuous_request)

    def process_candidates(self,*args,**kwargs):
        result=super().process_candidates(*args,**kwargs)
        if self._continuous:result['capture_rounds']=self.default_capture_window['rounds']
        return result

    def _collect_fps(self,session_id,serial,package,selection,emit,stop):
        if not self._continuous:return super()._collect_fps(session_id,serial,package,selection,emit,stop)
        from ios_continuous_evidence import seal_archive
        request=self._continuous_request
        if request is None:request=self.capture_request_for_session(session_id)
        if request['continuous']['run_id']!=session_id:raise ValueError('continuous session request changed')
        folder=self._capture_path.parent/'ios-continuous'
        sequence=count=0;receipt={};failure=None
        def send(kind,payload):
            nonlocal sequence
            ack=emit({'contract_version':CONTRACT,'session_id':session_id,'platform':'ios',
                'adapter_id':'perfcollect.ios.continuous','adapter_version':'public-1',
                'event_seq':sequence,'event':kind,'payload':payload})
            if ack.get('durable') is not True:raise ValueError('Public continuous event not durable')
            sequence+=1
        target={'device_id':serial,'app_id':package,'process_id':selection['pid'],
                'target_generation':0,'process_instance':None}
        send('session_info',{'public_capture_route':'ios_continuous','public_capture_window':self.default_capture_window,
            'public_notice':NOTICE,'selected_target':target,'user_selected_process':selection,
            'continuous_request':request,'parent_deadline_s':parent_deadline_seconds(request),
            'public_report_byte_limit':max(16*1024**2,request['continuous']['storage']['max_archive_bytes']//8)})
        def point(value):
            nonlocal count
            if value.get('run_id')!=session_id:raise ValueError('continuous point belongs to another session')
            sample=copy.deepcopy(value['sample'])
            send('sample_batch',{'batch_id':str(count),'validation':'passed','samples':[sample],
                'continuous_point':{k:copy.deepcopy(v) for k,v in value.items() if k!='sample'} | {'seq':count}})
            count+=1;return True
        source={}
        try:
            receipt=self._continuous_worker(self._fps_source,'capture',serial,package,folder,stop,
                selection=selection,on_point=point,continuous_request=request)
            source=receipt.get('result',{}).get('continuous') or {}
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
            native=source.get('native_activity') or {}
            if ((native.get('metrics') or {}).get('error_code')!=0 or native.get('protocol_resets')!=0 or
                    any(native.get(k)!=0 for k in ('argument_mismatches','parameter_records_pending','orphan_parameters'))):
                failure=failure or '原生帧统计未完整通过'
            if (source.get('outer_owner_audit') or {}).get('status')!='closed':
                failure=failure or '持续采集外层资源未确认关闭'
        except Exception as exc:failure=type(exc).__name__+': '+str(exc)[:1024]
        try:archive=seal_archive(self._capture_path,session_id,folder,request)
        except (OSError,ValueError) as exc:
            archive={'format':'ios-continuous-archive-v1','session_id':session_id,'error':str(exc)[:1024]}
            failure=failure or '持续原文封存失败：'+str(exc)[:1024]
        reason=source.get('stop_reason') or 'unknown'
        status='failed' if failure else 'cancelled' if reason=='user_requested' else 'complete'
        if source.get('status')=='degraded':
            unavailable=[name+': '+str(state.get('reason') or '不可用')[:256]
                for name,state in (source.get('sources') or {}).items()
                if state.get('availability')=='unavailable' or state.get('status') in ('unsupported','not_started_identity_unavailable')]
            reason+=' · 部分可选来源不可用'+('（'+'；'.join(unavailable)+'）' if unavailable else '，请查看来源状态')
        send('session_end',{'status':status,'reason':failure or reason,'sample_count':count,'batch_count':count,
            'continuous_archive':archive,'source_summary':receipt,'capability_status':source.get('status')})
        return {'status':status,'sample_count':count}
