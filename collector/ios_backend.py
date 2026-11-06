"""Optional iOS bridge. Synthetic transport is only accepted by explicit injection."""
import os
from platform_paths import platform_root
from pathlib import Path
import sys
import json
import threading
from copy import deepcopy


class IOSBackend:
    def __init__(self, adapter=None, request_type=None, *, production=False, environment_checker=None,
                 capture_profile=None, stream_window=None):
        from platform_capture import IOS_BOUNDED_PROFILE, IOS_STREAM_PROFILE, IOS_GRAPHICS_PROFILE, IOS_COMBINED_PROFILE, IOS_NETWORK_PROFILE, IOS_NETWORK30_PROFILE
        capture_profile = capture_profile or (os.environ.get('PERFCOLLECT_IOS_CAPTURE_PROFILE','minimal') if production else 'minimal')
        if capture_profile not in ('minimal', IOS_BOUNDED_PROFILE, IOS_STREAM_PROFILE, IOS_GRAPHICS_PROFILE, IOS_COMBINED_PROFILE, IOS_NETWORK_PROFILE, IOS_NETWORK30_PROFILE):
            raise ValueError('unsupported public iOS capture profile')
        self.event_capacity_profile = capture_profile if capture_profile != 'minimal' else None
        self._graphics_mode = capture_profile == IOS_GRAPHICS_PROFILE
        self._network_mode = capture_profile in (IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE)
        self._combined_mode = capture_profile in (IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE)
        self._include_gpu = False
        self._stream_mode = capture_profile in (IOS_STREAM_PROFILE, IOS_GRAPHICS_PROFILE, IOS_COMBINED_PROFILE, IOS_NETWORK_PROFILE, IOS_NETWORK30_PROFILE)
        if self._stream_mode:
            window = stream_window or os.environ.get('PERFCOLLECT_IOS_STREAM_WINDOW', '60s')
            if window not in ('short', '60s'):
                raise ValueError('unsupported iOS stream window')
            self.default_capture_window = ({'rounds':3,'timeout_s':15,'metrics':['进程内存', '进程CPU'],
                'mode':'points','start_label':'▶ 开始3轮验证'} if window == 'short' else
                {'rounds':120,'timeout_s':60,'duration_s':60,'mode':'duration',
                 'metrics':['进程CPU','进程内存','磁盘字节计数'],'start_label':'▶ 开始60秒采集验证'})
            self.capture_notice = ('iOS持续连接短测：最多3个观测点或15秒，逐点交付；可提前停止。' if window == 'short' else
                'iOS受控连续采集：采集窗口60秒，最多120个观测点；逐点交付，可提前停止。准备与归档另计；CPU首点预热不补零；60秒真机稳定性尚未验收。')
        if self._stream_mode:
            self._sysmon_window=deepcopy(self.default_capture_window)
            self._sysmon_notice=self.capture_notice
        if self._graphics_mode:
            self._configure_graphics_window()
        if self._network_mode:
            self._configure_network_window()
        elif self._combined_mode:
            self._configure_combined_window()
        self._stream_injected = adapter is not None
        self._environment_checker = environment_checker
        self._environment = None
        if adapter is None or request_type is None:
            source = os.environ.get('PERFCOLLECT_IOS_SOURCE')
            if not source:
                sibling = platform_root('ios')
                if (sibling / 'src' / 'perfcollectios').is_dir():
                    source = str(sibling)
            if source:
                sys.path.insert(0, str(Path(source).resolve() / 'src'))
            try:
                from perfcollectios import IOSAdapter, CaptureRequest
            except ImportError as exc:
                raise RuntimeError('iOS后端未安装；请配置PERFCOLLECT_IOS_SOURCE') from exc
            if adapter is None:
                if production:
                    from perfcollectios import diagnose_environment
                    self._environment_checker = environment_checker or diagnose_environment
                    if self.event_capacity_profile is None or self._stream_mode:
                        from perfcollectios.production import create_sysmon_observation_transport
                        transport = create_sysmon_observation_transport()
                    else:
                        from perfcollectios.production import VersionedDvtProviderFactory
                        from perfcollectios.sysmon_footprint import SysmonFootprintTransport
                        from perfcollectios.pmd_transport import PymobiledeviceTransport
                        transport = SysmonFootprintTransport(VersionedDvtProviderFactory(
                            interval_ms=1000, batch_size=1, target_policy='sysmon_observe',
                            sysmon_profile=capture_profile), discovery_transport=PymobiledeviceTransport(),
                            interval_ms=1000, batch_size=1)
                    adapter = IOSAdapter(transport)
                else:
                    adapter = IOSAdapter()
            request_type = request_type or CaptureRequest
        self.adapter, self.request_type = adapter, request_type
        self.execution = getattr(adapter.transport, 'execution', 'unknown')
        self._device_info = {}
        self._discovery_models = {}

    @property
    def capture_profiles(self):
        from platform_capture import IOS_STREAM_PROFILE, IOS_GRAPHICS_PROFILE, IOS_COMBINED_PROFILE, IOS_NETWORK_PROFILE, IOS_NETWORK30_PROFILE
        if self.event_capacity_profile not in (IOS_STREAM_PROFILE,IOS_GRAPHICS_PROFILE,IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE):
            return []
        return [
            {'id':IOS_STREAM_PROFILE,'label':'CPU、内存与磁盘（3轮短测）' if self._sysmon_window['rounds']==3 else 'CPU、内存与磁盘（60秒）',
             'start_label':self._sysmon_window['start_label'],'notice':self._sysmon_notice},
            {'id':IOS_GRAPHICS_PROFILE,'label':'全屏FPS验证（约10秒）',
             'start_label':'▶ 开始全屏FPS验证','notice':'约10秒全屏Core Animation FPS验证；所选App只作场景上下文，不代表App或小程序专属FPS。本方案不采CPU/内存；GPU候选字段仅保留原文诊断。'},
            {'id':IOS_COMBINED_PROFILE,'label':'CPU、内存、磁盘与全屏FPS（30秒实验）',
             'start_label':'▶ 开始30秒合并验证','notice':self._combined_notice(),'options':self._gpu_options()},
            {'id':IOS_NETWORK_PROFILE,'label':'CPU、内存、FPS与进程网络（15秒实验）',
             'start_label':'▶ 开始15秒网络合并验证','notice':self._network_notice(),'options':self._gpu_options()},
            {'id':IOS_NETWORK30_PROFILE,'label':'CPU、内存、FPS与进程网络（30秒实验）',
             'start_label':'▶ 开始30秒网络合并验证','notice':self._network30_notice(),'options':self._gpu_options()}]

    @staticmethod
    def _gpu_options():
        return [{'id':'include_gpu','label':'显示设备/引擎GPU利用率（实验口径，非App专属）','default':False}]

    def set_capture_options(self, options):
        if (not isinstance(options,dict) or set(options)-{'include_gpu'} or
                any(type(v) is not bool for v in options.values()) or
                (options and not self._combined_mode)):
            raise ValueError('不支持的iOS采集选项')
        self._include_gpu=options.get('include_gpu',False)
        # Rebuild the notice on every request so options cannot leak to the next run.
        if self._network_mode:
            self._configure_network_window()
        elif self._combined_mode:
            self._configure_combined_window()
        if self._include_gpu:
            self.capture_notice=self.capture_notice.replace('GPU默认仅原文','GPU可选展示').replace('GPU仅保留原文','GPU可选展示')
            self.capture_notice+=' GPU为设备/引擎利用率，来源定义的百分比，统计窗口与现代设备准确性未校准，不代表所选App。'

    @staticmethod
    def _network_notice():
        return '15秒实验网络合并，上限72个独立观测事件；同一父连接。网络是目标进程累计收发字节，不是速率；FPS为整屏，GPU默认仅原文。仅完成同设备同App的15秒联验，不代表跨设备或长期稳定性。'

    @staticmethod
    def _network30_notice():
        return '30秒实验网络合并，上限112个独立观测事件；同worker和父连接，逐点交付。网络为进程累计字节，FPS整屏，GPU默认仅原文；需可靠原生进程实例，达到预算明确停止。30秒真机尚未验证。'

    def _configure_network_window(self):
        from platform_capture import IOS_NETWORK30_PROFILE
        if self.event_capacity_profile==IOS_NETWORK30_PROFILE:
            self.default_capture_window={'rounds':112,'timeout_s':30,'duration_s':30,'mode':'duration',
                'metrics':['进程CPU','进程内存','磁盘字节计数','全屏Core Animation FPS','进程累计网络收发'],
                'start_label':'▶ 开始30秒网络合并验证'}
            self.capture_notice=self._network30_notice()
            return
        self.default_capture_window={'rounds':72,'timeout_s':15,'duration_s':15,'mode':'duration',
            'metrics':['进程CPU','进程内存','磁盘字节计数','全屏Core Animation FPS','进程累计网络收发'],'start_label':'▶ 开始15秒网络合并验证'}
        self.capture_notice=self._network_notice()

    @staticmethod
    def _combined_notice():
        return '30秒实验合并录制，上限96个独立观测事件；同一父连接，CPU/内存/磁盘与整屏FPS分别到点交付。FPS不代表App专属；GPU仅保留原文，网络未接入；合并真机尚未验收。'

    def _configure_combined_window(self):
        self.default_capture_window={'rounds':96,'timeout_s':30,'duration_s':30,'mode':'duration',
            'metrics':['进程CPU','进程内存','磁盘字节计数','全屏Core Animation FPS'],'start_label':'▶ 开始30秒合并验证'}
        self.capture_notice=self._combined_notice()

    def _configure_graphics_window(self):
        self.default_capture_window={'rounds':12,'timeout_s':10,'duration_s':10,'mode':'duration',
            'metrics':['全屏Core Animation FPS'],'start_label':'▶ 开始全屏FPS验证'}
        self.capture_notice='iOS全屏FPS受控验证：约10秒，上限12个观测；首个不完整窗口不补零。所选App只是上下文，不证明进程或小程序归属；GPU候选字段仅留原文诊断，图形服务真机可见性尚未验收。'

    def set_capture_profile(self, profile):
        from platform_capture import IOS_STREAM_PROFILE, IOS_GRAPHICS_PROFILE, IOS_COMBINED_PROFILE, IOS_NETWORK_PROFILE, IOS_NETWORK30_PROFILE
        if profile not in {p['id'] for p in self.capture_profiles}:
            raise ValueError('不支持的iOS采集方案')
        self.event_capacity_profile=profile
        self._graphics_mode=profile==IOS_GRAPHICS_PROFILE
        self._network_mode=profile in (IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE)
        self._combined_mode=profile in (IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE)
        self._include_gpu=False
        if self._network_mode:
            self._configure_network_window()
        elif self._combined_mode:
            self._configure_combined_window()
        elif self._graphics_mode:
            self._configure_graphics_window()
        else:
            self.default_capture_window=deepcopy(self._sysmon_window)
            self.capture_notice=self._sysmon_notice

    def configure_capture_output(self, path):
        self._capture_path = Path(path)

    def reset(self):
        self._device_info.clear()
        self._environment = None

    def environment_info(self):
        return deepcopy(self._environment)

    def _check_environment(self, refresh=False):
        if self._environment_checker is None:
            return
        if refresh or self._environment is None:
            self._environment = self._environment_checker(additional_requirements=('openpyxl',))
        result = self._environment
        if result.get('ok') is not True or result.get('static_ready') is not True:
            issues = result.get('issues') or [{'code': 'static_check_incomplete'}]
            details = '；'.join(str(item.get('code', 'unknown')) +
                               (': ' + str(item['name']) if item.get('name') else '') for item in issues[:6])
            executable = (result.get('host') or {}).get('executable', '未获取')
            raise RuntimeError('iOS运行环境未就绪（不是未检测到手机）：' + details +
                               '。当前解释器：' + executable +
                               '。请关闭当前工具，使用项目根目录start_perfcollect.bat启动公共工作台及已准备的iOS环境；不要继续使用旧uv进程。')

    def device_info(self, serial):
        return deepcopy(self._device_info.get(serial))

    def describe(self):
        return {**self.adapter.describe(), 'execution': self.execution}

    @staticmethod
    def _checked(result):
        if not result.get('ok'):
            raise RuntimeError(f"{result.get('code', 'backend_error')}: {result.get('reason', 'iOS请求失败')}")
        return result

    def devices(self):
        self._check_environment()
        result = self._checked(self.adapter.discover(timeout_s=10))
        # Preserve synthetic/unavailable states; never present a fixture as a phone.
        rows = [{**d, 'serial': d.get('device_id') or d.get('serial'),
                 'state': 'device' if self.execution == 'device_capture' and d.get('state') == 'discovered' else d.get('state'),
                 'discovery_state': d.get('state'), 'performance_ready': False}
                for d in result['devices']]
        from device_models import populate_models
        return populate_models(rows, self._discovery_models, self._discovery_model)

    def _discovery_model(self, serial):
        transport = self.adapter.transport
        discovery = getattr(transport, 'discovery', transport)
        runner = getattr(discovery, 'runner', None)
        if runner is None:
            return None
        reply = runner.run('trust_status', serial, None, threading.Event(), 3)
        device = reply['data']['device']
        if device.get('device_id') == serial:
            return device.get('model')

    def prepare(self, serial):
        self._device_info.pop(serial, None)
        self._check_environment(refresh=True)
        if getattr(self, '_continuous', False) and not self._stream_injected:
            # App inventory is fetched by the target picker. At this step
            # validate the selected USB connection and fetch device metadata only.
            runner = self.adapter.transport.discovery.runner
            reply = runner.run('trust_status', serial, None, threading.Event(), 15)['data']
            device = reply.get('device') or {}
            if device.get('device_id') != serial or reply.get('paired') is not True:
                raise ValueError('iOS 所选设备身份或配对状态未确认')
            result = {'device': device}
        elif self._stream_mode and not self._stream_injected:
            # Device/app context uses Lockdown; the selected performance source
            # validates its own DVT permission during target/start checks.
            result=self._checked(self.adapter.transport.discovery.preflight(serial,None,threading.Event(),30))
        else:
            result = self._checked(self.adapter.preflight(serial, timeout_s=30))
        device = result.get('device') or {}
        self._device_info[serial] = {'model':device.get('model'), 'system_version':device.get('os_version'),
                                     'metadata':deepcopy(device)}
        return serial

    def validate_target(self, serial, package, stop):
        self._check_environment()
        if (self._graphics_mode or self._combined_mode) and not self._stream_injected:
            self._checked(self.adapter.transport.discovery.preflight(serial,package,stop,30))
        else:
            self._checked(self.adapter.preflight(serial, package, stop, timeout_s=30))

    def apps(self, serial):
        self._check_environment()
        return self.adapter.apps(serial, timeout_s=15)

    def collect(self, session_id, serial, package, emit, stop):
        self._check_environment()
        if self._stream_mode:
            if not hasattr(self, '_capture_path'):
                raise RuntimeError('持续采集证据目录尚未配置')
            from platform_evidence import publish_archive
            adapter = self.adapter
            if not self._stream_injected:
                from perfcollectios import IOSAdapter
                if self._combined_mode:
                    from perfcollectios.combined_stream import CombinedTransport
                    options={'max_points':72,'duration_s':15,'include_network':True} if self._network_mode else {'max_points':96,'duration_s':30}
                    if self.event_capacity_profile=='sdk_sysmon_graphics_network_30s':
                        options={'max_points':112,'duration_s':30,'include_network':True,'network_window_s':30}
                    adapter = IOSAdapter(CombinedTransport(self._capture_path.parent,include_gpu=self._include_gpu,**options))
                elif self._graphics_mode:
                    from perfcollectios.graphics_stream import GraphicsTransport
                    adapter = IOSAdapter(GraphicsTransport(self._capture_path.parent,
                        max_points=12,duration_s=10))
                else:
                    from perfcollectios.stream_transport import PersistentSysmonTransport
                    adapter = IOSAdapter(PersistentSysmonTransport(
                    self._capture_path.parent, max_points=self.default_capture_window['rounds'],
                    duration_s=self.default_capture_window['timeout_s'], interval_ms=1000,
                    include_cpu=True, include_process_memory=True, include_process_io=True))
            refs = []
            def forward(event):
                if event['event'] == 'session_info':
                    event = deepcopy(event)
                    event['payload'].update(public_capture_route='ios_network' if self._network_mode else 'ios_combined' if self._combined_mode else ('ios_graphics' if self._graphics_mode else 'ios_stream'),
                        public_capture_window=self.default_capture_window,
                        public_notice=self.capture_notice)
                ack = emit(event)
                if event['event'] == 'sample_batch' and ack.get('durable'):
                    raw = json.loads(event['payload']['raw_evidence']['text'])
                    refs.extend(raw['native_evidence_ref'].values())
                return ack
            request = self.request_type.interactive(session_id, serial, package, max_batches=self.default_capture_window['rounds'],
                preflight_timeout_s=30, first_batch_timeout_s=30, read_timeout_s=10,
                **({'event_budget':116} if self.event_capacity_profile=='sdk_sysmon_graphics_network_30s' else {}))
            try:
                result = adapter.collect(request, forward, stop)
            except BaseException as exc:
                summary = getattr(exc, 'summary', {})
                publish_archive(self._capture_path, session_id, refs, summary, incomplete=True)
                raise
            publish_archive(self._capture_path, session_id, refs, result)
            return result
        request = self.request_type.interactive(session_id, serial, package, event_budget=100000,
                                    max_batches=1 if self.event_capacity_profile else 10000,
                                    preflight_timeout_s=30, first_batch_timeout_s=30,
                                    read_timeout_s=30)
        return self.adapter.collect(request, emit, stop)
