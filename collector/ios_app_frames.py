"""Public iOS process-FPS bridge: preparation and capture use separate owned workers."""
import copy
import hashlib
import json
import os
from platform_paths import platform_root
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import uuid

from ios_backend import IOSBackend
from platform_capture import CONTRACT

PROFILE='ios_app_frames_180s'
AUDIT_PROFILE='ios_app_frames_receive_25s'
PINS={
 'fps_candidates.py':'2ca882b2c611bf32cd3d9296a73866c19c49ded7ea92c06c62d514aa3f99114c',
 'ios_target_preparation.py':'daab21e2b05ef952691a352bb88517713687cb5138f2a89553844b5805f005cd',
 'activity_long_capture.py':'4f52cd6d433f92ef98e554faddb33d1ceb873c1556617d06ed2a19b321078ef0',
 'activity_stages.py':'ade04996b6303619ba46e24172ec9c618a8bb4cebd1fb1511795d59c23e90fc8',
 'activity_frame_probe.py':'633107841739b6ea19b469783c296cdbd0421d326d6ba983bf5a6dc984c396f3',
 'activity_read_owner.py':'802b33627ea0f2f0bf0ae33268bd581f066155f490b863ef548d33001669978d',
 'dtx_budget.py':'e80f6f3338f1fcd777277cb34e7c47bd192a40b5c08ba79a914563634880c5df',
 'receive_audit.py':'243d680de686c6a0f87612bca2ada79dd96332cb0f2bbcaff04d91613b78c1b4',
 'receive_audit_verify.py':'242551eccb7feb1ff4f7481aca01728faa9197ddfebf6feb607553dfe22ecbd8',
 'app_sync_diagnostic.py':'782e8ac9b74482f718f764f669ec060347ad0987a59799617e23a5a1f886edd3',
}
NOTICE='180秒实验性进程/图形对象FPS单源；CPU与内存仅在准备阶段探测。多个图形对象分别绘制，不相加；小游戏归属需用户确认。180秒真机稳定性尚未验收。'
WINDOW={'rounds':4096,'duration_s':180,'timeout_s':180,'mode':'duration','metrics':['实验性进程/对象帧统计FPS'],'start_label':'▶ 开始180秒FPS采集'}
AUDIT_NOTICE='25秒接收链诊断：单源持续连接，记录DTX分片至原文的关联；用于定位协议失败，不代表FPS已修复或180秒稳定性通过。'
AUDIT_WINDOW={**WINDOW,'duration_s':25,'timeout_s':25,'metrics':['接收链关联审计','可用时记录实验性FPS'],'start_label':'▶ 开始25秒接收诊断'}

def verify_sources(root):
    for name,digest in PINS.items():
        if hashlib.sha256((root/'src/perfcollectios'/name).read_bytes()).hexdigest()!=digest:
            raise ValueError('iOS FPS source version mismatch: '+name)


def final_error(receipt, stderr=''):
    if receipt.get('status')!='returned':return receipt.get('error',{}).get('reason','iOS worker未完整返回')
    if receipt.get('unsettled'):return 'iOS worker仍有未结束任务'
    if any(item.get('status')!='closed' for item in receipt.get('cleanup',[])):return 'iOS外层资源关闭失败'
    wire=receipt.get('wire_budget',{})
    if wire.get('events_omitted') or wire.get('relay',{}).get('events_omitted'):return 'iOS关闭审计记录不完整'
    if wire.get('budget_error') or wire.get('budget_rejection'):return 'iOS通信预算拒绝'
    if any(e.get('kind')=='reader_exception' for e in wire.get('events',[])):return 'iOS底层读连接异常'
    if any(x in stderr.lower() for x in ('unprocessed message','traceback (most recent call last)','reader exiting with error')):return 'iOS worker日志记录了异常'
    return None


def run_worker(root, mode, serial, app_id, folder, stop, *, selection=None, on_point=None, receive_audit=False, continuous_request=None):
    verify_sources(root)
    if continuous_request is not None:
        from ios_continuous_backend import verify_sources as verify_continuous
        from ios_continuous_contract import parent_deadline_seconds, validate_request
        continuous_request=validate_request(continuous_request)
        verify_continuous(root)
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=False)
    request={'mode':mode,'ios_source':str(root),'serial':serial,'app_id':app_id,
             'output':str(folder/'source'),'result_file':str(folder/'result.json'),'selection':selection,'receive_audit':receive_audit,
             **({'continuous_request':continuous_request} if continuous_request is not None else {})}
    (folder/'request.json').write_text(json.dumps(request,ensure_ascii=False),encoding='utf-8')
    python=root/'.venv-ios/Scripts/python.exe'
    if not python.is_file():raise ValueError('iOS专用解释器未准备')
    messages=queue.Queue(maxsize=2)
    line_limit=1024**2 if continuous_request is not None else 128*1024
    point_limit=continuous_request['continuous']['limits']['max_points'] if continuous_request is not None else 4096
    reader_done=threading.Event()
    with (folder/'stderr.log').open('wb') as stderr:
        process=subprocess.Popen([str(python),'-B',str(Path(__file__).with_name('ios_fps_worker.py')),str(folder/'request.json')],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=stderr,text=True,encoding='utf-8',
            env={**os.environ,'PYTHONIOENCODING':'utf-8','PYTHONDONTWRITEBYTECODE':'1'},
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        def offer(message):
            while not reader_done.is_set():
                try:messages.put(message,timeout=.1);return
                except queue.Full:pass
        def read():
            try:
                while True:
                    line=process.stdout.readline(line_limit+2)
                    if not line:break
                    if len(line.encode('utf-8'))>line_limit:raise ValueError('iOS IPC line budget')
                    offer(json.loads(line))
            except BaseException as exc:offer(exc)
            finally:offer(None)
        reader=threading.Thread(target=read,daemon=True);reader.start()
        started=time.monotonic()
        deadline=started+(parent_deadline_seconds(continuous_request) if continuous_request is not None else 40 if mode=='prepare' else 45 if receive_audit else 220)
        startup_failure=None
        stop_sent=False;expected=0
        try:
            while True:
                if time.monotonic()>deadline:raise TimeoutError('iOS owned worker deadline')
                if stderr.tell()>4*1024**2:raise ValueError('iOS worker diagnostic log budget')
                if continuous_request is not None and not expected and not stop_sent and not stop.is_set() and time.monotonic()>started+continuous_request['continuous']['startup_timeout_s']:
                    startup_failure='iOS持续多源首点启动超时'
                if (stop.is_set() or startup_failure) and not stop_sent and process.poll() is None:
                    process.stdin.write('{"stop":true}\n');process.stdin.flush();stop_sent=True
                    if continuous_request is not None:
                        p=continuous_request['continuous']
                        deadline=min(deadline,time.monotonic()+sum(p[k] for k in ('stop_grace_s','derive_grace_s','finalize_grace_s','parent_reap_grace_s')))
                try:message=messages.get(timeout=.1)
                except queue.Empty:continue
                if message is None:break
                if isinstance(message,BaseException):raise message
                if 'point' in message:
                    if message.get('seq')!=expected or expected>=point_limit or on_point is None:raise ValueError('iOS IPC point sequence')
                    if on_point(message['point']) is not True:raise ValueError('Public receiver rejected point')
                    process.stdin.write(json.dumps({'ack':expected})+'\n');process.stdin.flush();expected+=1
                elif message!={'finished':True}:raise ValueError('Unknown iOS worker message')
            process.wait(timeout=max(.1,min(3,deadline-time.monotonic())))
            if process.returncode:raise RuntimeError('iOS worker失败，请查看原始诊断日志')
        finally:
            reader_done.set()
            if process.poll() is None:process.kill();process.wait(timeout=3)
            reader.join(timeout=1)
            process.stdin.close();process.stdout.close()
    if not (folder/'result.json').is_file():raise ValueError('Missing iOS worker result')
    if (folder/'result.json').stat().st_size>4*1024**2:raise ValueError('Worker result exceeds bound')
    result=json.loads((folder/'result.json').read_text(encoding='utf-8'))
    error=startup_failure or final_error(result,(folder/'stderr.log').read_text(encoding='utf-8',errors='replace'))
    result['public_owner_error']=error
    return result


class IOSAppFramesBackend(IOSBackend):
    supports_process_selection=True
    def __init__(self,*args,worker=None,**kwargs):
        from platform_capture import IOS_STREAM_PROFILE
        requested=kwargs.pop('capture_profile',None) or os.environ.get('PERFCOLLECT_IOS_CAPTURE_PROFILE')
        kwargs['capture_profile']=IOS_STREAM_PROFILE if requested in (None,PROFILE,AUDIT_PROFILE) else requested
        super().__init__(*args,**kwargs)
        self._legacy_profiles=super().capture_profiles
        self._fps_worker=worker or run_worker
        self._fps_source=Path(os.environ.get('PERFCOLLECT_IOS_SOURCE') or platform_root('ios'))
        self._prepared=None
        if requested in (None,PROFILE,AUDIT_PROFILE):self.set_capture_profile(requested or PROFILE)
        else:self._app_frames=False  # Base constructor already configured an explicit legacy profile.
    @property
    def capture_profiles(self):
        return [{'id':AUDIT_PROFILE,'label':'接收链诊断（25秒）','start_label':AUDIT_WINDOW['start_label'],'notice':AUDIT_NOTICE,'process_selection':True},
                {'id':PROFILE,'label':'进程/对象FPS（180秒实验）','start_label':WINDOW['start_label'],'notice':NOTICE,'process_selection':True}]+getattr(self,'_legacy_profiles',super().capture_profiles)
    def set_capture_profile(self,profile):
        if profile in (PROFILE,AUDIT_PROFILE):
            self.event_capacity_profile=profile;self._app_frames=True;self._receive_audit=profile==AUDIT_PROFILE
            self._stream_mode=True;self._graphics_mode=False;self._combined_mode=False;self._network_mode=False
            self.default_capture_window=copy.deepcopy(AUDIT_WINDOW if self._receive_audit else WINDOW)
            self.capture_notice=AUDIT_NOTICE if self._receive_audit else NOTICE;self._include_gpu=False
        else:
            self._app_frames=False;super().set_capture_profile(profile)
    def set_capture_options(self,options):
        if getattr(self,'_app_frames',False):
            if options not in ({},None):raise ValueError('App FPS没有设备GPU选项')
        else:super().set_capture_options(options)
    def set_process_evidence_root(self,path):self._fps_preparation_root=Path(path)
    def reset(self):
        super().reset();self._prepared=None
    def validate_target(self,serial,package,stop):
        if not self._app_frames:return super().validate_target(serial,package,stop)
        self._check_environment()
        if stop.is_set():raise ValueError('已取消')
    def process_candidates(self,serial,package,stop):
        self._check_environment()
        self._prepared=None
        folder=self._fps_preparation_root/uuid.uuid4().hex
        receipt=self._fps_worker(self._fps_source,'prepare',serial,package,folder,stop)
        report=receipt.get('result')
        if not isinstance(report,dict) or not report.get('ok'):raise ValueError(receipt.get('error') or '候选准备失败')
        if receipt.get('public_owner_error'):
            # The process has exited, so users may still select saved true identities.
            report=copy.deepcopy(report)
            for row in report['candidates']:row['recommended']=False
            report['recommended_pid']=None
            report['presentation']['summary']='准备阶段未完整通过；候选可手选，CPU/内存不作强推荐。'
        self._prepared={'serial':serial,'package':package,'report':report}
        result=copy.deepcopy(report)
        result['capture_route']=None
        result['capture_rounds']=4096
        result['presentation']['notice']=self.capture_notice
        return result
    def _selection(self,serial,package,selection):
        prepared=self._prepared
        if not prepared or (prepared['serial'],prepared['package'])!=(serial,package):raise ValueError('请重新探测候选')
        if selection.get('snapshot_id')!=prepared['report']['snapshot_id'] or selection.get('app_id')!=package:
            raise ValueError('候选快照不匹配')
        if not any(row.get('selection')==selection for row in prepared['report']['candidates']):
            raise ValueError('候选身份不在已准备快照中')
        if not selection['prepared_monotonic_ns']<=time.monotonic_ns()<selection['expires_monotonic_ns']:
            raise ValueError('候选已过期，请重新探测')
    def collect_selected_process(self,session_id,serial,package,selection,emit,stop,**kwargs):
        if not self._app_frames:raise ValueError('所选进程请使用进程/对象FPS采集方案')
        self._selection(serial,package,selection)
        return self._collect_fps(session_id,serial,package,selection,emit,stop)
    def collect(self,session_id,serial,package,emit,stop):
        if not self._app_frames:return super().collect(session_id,serial,package,emit,stop)
        result=self.process_candidates(serial,package,stop)
        # Main application identity is the exact bundle resolution, never the recommended child.
        main=next((row for row in result['candidates'] if row.get('candidate_basis')=='bundle_pid_snapshot'),None)
        if main is None:raise ValueError('准备结果缺少应用主进程')
        return self.collect_selected_process(session_id,serial,package,main['selection'],emit,stop)
    def _collect_fps(self,session_id,serial,package,selection,emit,stop):
        seq=count=0
        def send(kind,payload):
            nonlocal seq
            ack=emit({'contract_version':CONTRACT,'session_id':session_id,'platform':'ios',
                'adapter_id':'perfcollect.ios.activity.app_frames','adapter_version':'public-1',
                'event_seq':seq,'event':kind,'payload':payload})
            if ack.get('durable') is not True:raise ValueError('Public event not durable')
            seq+=1
        send('session_info',{'public_capture_route':'ios_app_frames','public_capture_window':self.default_capture_window,
             'public_notice':self.capture_notice,'user_selected_process':selection,'metrics_scope':'process_and_graphics_object',
             'receive_audit_enabled':self._receive_audit})
        folder=self._capture_path.parent/'ios-fps-native'
        failure=None;receipt={};activity={}
        def point(value):
            nonlocal count
            window=value['window'];group=window['emitter_group']
            if count>=4096 or value['pid']!=selection['pid'] or not isinstance(group,list) or len(group)!=5 or group[0]!=selection['pid']:
                raise ValueError('FPS PID/object/budget differs from selection')
            key='fps.object_'+hashlib.sha256(json.dumps(group,sort_keys=True).encode()).hexdigest()[:12]
            metric={'value':value.get('value'),'unit':'fps','scope':'process','source':'Activity.PresentedFrameStats',
                'source_version':'native-long-1','semantic_status':'experimental','quality':{'status':value.get('status')},
                'label':'FPS（进程 '+str(selection['pid'])+'，对象 '+key[-6:]+'）','statistic':'source_window_frame_count_rate',
                'window':{'kind':'native_encoded_interval','reason':'设备时间基换算；保留原生窗口于证据'},
                'render_object':group,'reason':'实验性目标进程图形对象帧统计；不计算Jank'}
            sample={'sample_id':str(count),'index':0,'observation_mode':'metric_update','observation_source':key,
                'target':{'device_id':serial,'app_id':package,'process_id':selection['pid'],
                          'target_generation':0,'process_instance':selection.get('discovery_instance')},
                'source_timestamp':{'value':window['native_end'],'unit':'ns','clock_domain':'ios.activity.mapped_seconds'},
                'metrics':{key:metric}}
            # Native time uses an observed device timebase, not an assumed nanosecond tick.
            duration=window['conditional_duration_seconds']
            if not duration or window['native_duration']<=0:raise ValueError('Missing native window clock')
            sample['source_timestamp']['unit']='s'
            sample['source_timestamp']['value']=window['native_end']*duration['approximation']/window['native_duration']
            send('sample_batch',{'batch_id':str(count),'validation':'passed','samples':[sample],
                                'raw_evidence':{'text':json.dumps({'ios_app_frames_point':value},ensure_ascii=False)}})
            count+=1
            return True
        try:
            receipt=self._fps_worker(self._fps_source,'capture',serial,package,folder,stop,selection=selection,on_point=point,receive_audit=self._receive_audit)
            failure=receipt.get('public_owner_error')
            activity=(receipt.get('result') or {}).get('activity') or {}
            if activity.get('status') not in ('completed','stopped'):
                source_error=activity.get('error')
                if isinstance(source_error,dict):
                    source_error=' · '.join(str(source_error[k]) for k in ('code','stage','reason','message') if source_error.get(k))
                failure=str(source_error) if source_error else failure or 'FPS来源未完成'
            if (activity.get('durability') or {}).get('ACKed_selected_windows')!=count:
                failure=failure or 'FPS源确认点与公共落盘点不一致'
            durability=activity.get('durability') or {}
            if (activity.get('derivation_status')!='completed' or
                    type(durability.get('last_fully_decoded_seq')) is not int or
                    durability.get('last_fully_decoded_seq')!=durability.get('confirmed_source_messages')):
                failure=failure or 'FPS已落盘原文尚未完成派生，请检查源阶段诊断'
            if (activity.get('source_termination') or {}).get('integrity',{}).get('status')!='local_cancel_reply_and_queues_drained':
                failure=failure or 'FPS来源未确认停止回复和队列排空'
            handoff=activity.get('read_handoff') or {}
            delivered=handoff.get('delivered_results')
            if (handoff.get('maximum_read_tasks')!=1 or handoff.get('closed') is not True or handoff.get('unsettled') or
                    handoff.get('retained_result') is not None or handoff.get('delivery_failure') or
                    type(delivered) is not int or delivered!=(activity.get('durability') or {}).get('confirmed_source_messages')):
                failure=failure or '读取结果交接未完整确认，请检查read_handoff原文'
            if self._receive_audit and receipt.get('receive_audit',{}).get('status')!='consistent_observed':
                failure=failure or '接收审计未认证一致，请检查原文诊断'
            if self._receive_audit:
                counts=receipt.get('receive_audit',{}).get('layer_counts',{})
                if any(counts.get(k)!=delivered for k in ('tap_get','source_received','archive_committed')):
                    failure=failure or 'Tap读取与源接收/归档数不一致'
        except Exception as exc:failure=type(exc).__name__+': '+str(exc)[:1024]
        from ios_fps_evidence import seal_archive
        try:archive=seal_archive(self._capture_path,session_id,folder)
        except (OSError,ValueError) as exc:
            archive={'format':'ios-app-fps-archive-v1','session_id':session_id,'error':str(exc)[:1024]}
            failure=failure or '原始证据归档失败：'+str(exc)[:1024]
        status='failed' if failure else 'cancelled' if stop.is_set() or (activity.get('status')=='stopped' and not self._receive_audit) else 'complete'
        send('session_end',{'status':status,'reason':failure or ('stop_requested' if status=='cancelled' else 'receive_diagnostic_window_end' if self._receive_audit else 'duration_limit'),
            'sample_count':count,'batch_count':count,'ios_fps_archive':archive,'source_summary':receipt,
            'receive_audit_status':receipt.get('receive_audit',{}).get('status') if self._receive_audit else None})
        return {'status':status,'sample_count':count}
