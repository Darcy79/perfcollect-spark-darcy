"""Optional Harmony bridge. All device commands stay in the Harmony backend."""
import os
from platform_paths import platform_root, use_backend_source
from pathlib import Path
from copy import deepcopy
import uuid
import hashlib
import re
from datetime import datetime, timezone
import json
import time
import threading


class HarmonyBackend:
    execution = 'device_capture'
    supports_hosted_scene = True
    supports_stream_probe = True
    supports_process_selection = True
    supports_application_readiness = True
    default_capture_window = {'rounds': 30, 'timeout_s': 45, 'metrics': ['CPU', 'PSS内存']}
    def __init__(self, *, include_temperature=None, include_fps=None,
                 include_network=None, include_gpu=None, capture_profile=None):
        options={'temperature':include_temperature,'fps':include_fps,
                 'network':include_network,'gpu':include_gpu}
        labels={'temperature':'设备温度','fps':'FPS / Jank / BigJank','network':'整机网络','gpu':'整机GPU'}
        for name,value in options.items():
            env_name='PERFCOLLECT_HARMONY_'+name.upper()
            if value is None:
                setting=os.environ.get(env_name,'1')
                if setting not in ('0','1'):
                    raise ValueError(env_name+' must be 0 or 1')
                value=setting=='1'
            if type(value) is not bool:
                raise ValueError('include_'+name+' must be bool')
            options[name]=value
            setattr(self,'_include_'+name,value)
        if any(options.values()):
            self.default_capture_window = {'rounds':5, 'timeout_s':25,
                'metrics':['CPU','PSS内存']+[labels[k] for k,v in options.items() if v]}
        self.capture_profile = capture_profile or os.environ.get('PERFCOLLECT_HARMONY_CAPTURE_PROFILE','app_recording')
        if self.capture_profile not in ('app_window','owned_n60','app_recording'):
            raise ValueError('unsupported Harmony capture profile')
        if self.capture_profile == 'owned_n60':
            self.default_capture_window = {'rounds':60,'timeout_s':90,'mode':'points',
                'metrics':['CPU','PSS内存']+[labels[k] for k,v in options.items() if v],'start_label':'▶ 开始采集'}
            self.capture_notice = '最多采集60轮，超时上限90秒，可提前停止；指标来源与范围见图表说明。'
        source = os.environ.get("PERFCOLLECT_HARMONY_SOURCE")
        if not source:
            # Development checkout discovery; no absolute machine path in product.
            sibling = platform_root("harmonyos")
            if (sibling / "src" / "perfcollectharmony").is_dir():
                source = str(sibling)
        if source:
            use_backend_source(source, 'perfcollectharmony')
        try:
            from perfcollectharmony.hdc import HdcClient, find_hdc
            from perfcollectharmony.adapter import HarmonyAdapter
            from perfcollectharmony.core import CaptureRequest
        except ImportError as exc:
            raise RuntimeError("Harmony后端未安装；请配置PERFCOLLECT_HARMONY_SOURCE源码目录") from exc
        self.adapter = HarmonyAdapter.bounded(find_hdc(os.environ.get("PERFCOLLECT_HDC")),
                                              output_budget_bytes=2 * 1024 * 1024)
        if self.capture_profile == 'app_recording':
            limits = self.adapter.app_recording_limits()
            self.default_capture_window = {'mode':'manual', 'rounds':None, 'timeout_s':None,
                'metrics':['CPU','PSS内存','进程磁盘读写速率']+[labels[k] for k,v in options.items() if v],
                'start_label':'▶ 开始采集', **{key: limits[key] for key in (
                    'max_duration_s', 'max_samples', 'max_raw_bytes', 'max_segments', 'max_index_bytes')}}
            self.capture_notice = None
        self.client = self.adapter.client
        self.request_type = CaptureRequest
        self._device_info = {}
        self._discovery_models = {}
        self._discovery_ids = {}
        self._wifi_selection = None
        self._wifi_query_lock = threading.Lock()

    def reset(self):
        self.close_warmup()
        self._wifi_selection = None
        self._device_info.clear()
        self._process_scope = None
        self._app_snapshot = None

    def warmup(self, serial):
        self.close_warmup()
        if getattr(self, 'capture_profile', None) == 'app_recording':
            self._app_help = self.adapter.open_app_help_session(serial)
            self._app_help.start()

    def close_warmup(self):
        session = getattr(self, '_app_help', None)
        if session is not None:
            self._app_help = None
            session.close()

    def set_process_evidence_root(self, root):
        self._process_evidence_root = Path(root)

    @staticmethod
    def _require_single_point(event):
        if event['event'] == 'sample_batch':
            samples=event['payload'].get('samples')
            if not isinstance(samples,list) or len(samples)!=1:
                raise ValueError('持续流必须逐点交付，不能等待多个样本成批发送')

    @staticmethod
    def _save_process_evidence(scope, name, value):
        # Exclusive creation, flush and fsync precede parsing/acknowledgement.
        path = scope['folder'] / name
        with path.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        return str(path)

    supports_quick_process_list = True

    def process_candidates(self, serial, package, stop, *, measure=True):
        from perfcollectharmony.process_selection import select_user_process
        from dataclasses import asdict
        native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        generation = str(uuid.uuid4())
        root = getattr(self, '_process_evidence_root', None)
        if root is None:
            raise RuntimeError('候选原始证据目录未配置。')
        folder = root / generation
        folder.mkdir(parents=True, exist_ok=False)
        scope = {'serial': serial, 'package': package, 'generation': generation,
                 'observations': [], 'raw': [], 'attempts': 0, 'folder': folder}
        self._save_process_evidence(scope, 'candidates.json', native)
        if stop.is_set():
            raise ValueError('候选探测已取消。')
        if measure:
            from perfcollectharmony.process_selection import observe_process_candidates
            help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
            self._save_process_evidence(scope, 'help.json', asdict(help_response))
            def record_raw(record):
                self._save_process_evidence(scope, 'auto-'+str(len(scope['raw']))+'-raw.json', record)
                scope['raw'].append(record)
            result = observe_process_candidates(self.adapter, native, package, help_response,
                connect_key=serial, connection_generation=generation, record_raw=record_raw,
                authorized=True, stop_event=stop, total_timeout_s=20, per_pid_timeout_s=5, max_candidates=8)
            self._save_process_evidence(scope, 'observations.json', result)
            scope['observations'] = deepcopy(result['candidates'])
            if stop.is_set():
                raise ValueError('候选探测已取消。')
            # Measurements can take up to the finite budget. Bind the displayed list
            # against a new snapshot, rather than expiring all choices before display.
            native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
            self._save_process_evidence(scope, 'selection-candidates.json', native)
        else:
            from perfcollectharmony.process_selection import process_candidates
            result = process_candidates(native, package, connect_key=serial, connection_generation=generation)
        observed_times = {record['pid']: (record.get('response') or {}).get('received_host_utc')
                          for record in scope['raw']}
        rows = []
        for row in result['candidates']:
            selection = select_user_process(native, package, row['pid'], row['name'],
                connect_key=serial, connection_generation=generation)
            recommended = row['pid'] == result.get('recommended_pid')
            rows.append({**row, 'selection': selection, 'observed_host_utc': observed_times.get(row['pid']),
                         'recommended': recommended,
                         'detail': '本轮已观测候选中CPU较活跃，仅供参考' if recommended else None})
        self._process_scope = scope
        advice = result.get('recommendation') or {}
        scope['recommendation'] = deepcopy(advice)
        coverage = str(advice.get('observed_complete_candidates', 0))+'/'+str(len(rows))
        summary = '已自动探测CPU/内存（有效观测'+coverage+'）。'
        summary += '已按本轮CPU活动度给出参考推荐，可选择其他进程。' if result.get('recommended_pid') is not None else '没有唯一的活动度推荐，请参考数值选择进程。'
        if not measure:
            summary = '可直接选择进程；需要按CPU活动度推荐时点击重新探测。'
        return {'ok': True, 'candidates': rows, 'recommendation': advice,
                'capture_route': 'finite_stream_probe', 'capture_rounds': 5, 'presentation': {
            'title': '选择微信进程',
            'summary': summary+'开始后先做5轮验证并自动结束；小游戏归属未自动确认，FPS需另行绑定渲染目标。',
            'empty': '未发现微信候选进程，请先在手机打开微信并重新探测。',
            'candidates': {str(row['pid']): {'label': row['name']+' · PID '+str(row['pid'])}
                           for row in rows}}}

    def _selection_scope(self, serial, package, selection):
        scope = getattr(self, '_process_scope', None)
        if (not scope or (scope['serial'], scope['package'], scope['generation']) !=
                (serial, package, selection.get('connection_generation'))):
            raise ValueError('候选已失效，请重新探测。')
        return scope

    def observe_process(self, serial, package, selection, stop):
        from perfcollectharmony.process_selection import probe_process_snapshot
        scope = self._selection_scope(serial, package, selection)
        if scope['attempts'] >= 8:
            raise ValueError('本次候选最多读取8次，请重新探测。')
        scope['attempts'] += 1
        native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        prefix = 'observe-' + str(scope['attempts'])
        self._save_process_evidence(scope, prefix+'-apps.json', native)
        if stop.is_set():
            raise ValueError('候选读取已取消。')
        help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        from dataclasses import asdict
        self._save_process_evidence(scope, prefix+'-help.json', asdict(help_response))
        def record_raw(record):
            self._save_process_evidence(scope, prefix+'-raw.json', record)
            scope['raw'].append(record)
        result = probe_process_snapshot(self.adapter, native, package, selection['pid'], selection['process_name'],
            help_response, connect_key=serial, connection_generation=scope['generation'],
            record_raw=record_raw, authorized=True)
        scope['observations'].append(result)
        result['observed_host_utc'] = datetime.now(timezone.utc).isoformat()
        return {'ok': True, 'observation': result}

    def collect_selected_process(self, session_id, serial, package, selection, emit, stop,
                                 scene=None, finite_probe=False):
        from perfcollectharmony.process_selection import prepare_user_stream
        if not finite_probe:
            raise ValueError('所选进程当前先完成显式5轮验证，尚未开放长期采集。')
        scope = self._selection_scope(serial, package, selection)
        native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        if stop.is_set():
            raise ValueError('采集已取消。')
        identity = self.client.process_identity(serial, selection['pid'])
        from dataclasses import asdict
        preflight = {'apps': native, 'identity': {k: asdict(v) for k,v in identity.items()}}
        self._save_process_evidence(scope, 'start-'+session_id+'.json', preflight)
        request = prepare_user_stream({**selection, 'scene_note': scene}, session_id, native,
            identity_results=identity, rounds=5, timeout_s=25, idle_timeout_s=5)
        help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        def forward(event):
            self._require_single_point(event)
            if event['event'] == 'session_info':
                event = deepcopy(event)
                event['payload'].update(user_selected_process=request.user_selection,
                    host_selection_evidence=native, candidate_observations=deepcopy(scope['observations']),
                    candidate_recommendation=deepcopy(scope.get('recommendation')),
                    candidate_observation_raw=deepcopy(scope['raw']),
                    user_selection_preflight_evidence=preflight,
                    hosted_target={'requested_scene_ref': scene, 'mini_program_attribution': 'not_automatically_verified'},
                    public_capture_route='finite_stream_probe',
                    public_notice='5轮所选进程CPU/内存观测；不代表小游戏独立归属或专属FPS')
            return emit(event)
        return self.adapter.probe_stream(request, forward, stop, apps_response=native,
                                         help_response=help_response, authorized=True)

    def device_info(self, serial):
        return deepcopy(self._device_info.get(serial))

    def describe(self):
        return self.adapter.describe()

    def devices(self):
        result, devices = self.client.list_targets()
        if not result.ok:
            raise RuntimeError("HDC设备枚举失败：" + result.combined_output[:200])
        rows = [{"serial": d.connect_key, "state": "device" if d.usable else d.state,
                 "model": None, "transport": getattr(d, 'transport', 'unknown'), "platform": "harmonyos"}
                for d in devices if not d.is_uart]
        from perfcollect.devices.device_models import populate_models
        online = {row['serial'] for row in rows if row['state'] == 'device' and row['transport'] in ('usb', 'tcp')}
        now = time.monotonic()
        for key in self._discovery_ids.keys() - online:
            del self._discovery_ids[key]
        for row in rows:
            key = row['serial']
            if key in online:
                identity, expires = self._discovery_ids.get(key, (None, 0))
                if now >= expires:
                    identity = self._physical_identity(key)
                    self._discovery_ids[key] = (identity, now + 15)
                row['identity'] = identity
            if row['transport'] == 'tcp':
                row['transport'] = 'wifi'
        return populate_models(rows, self._discovery_models, self._discovery_model)

    def _physical_identity(self, serial):
        from perfcollectharmony.hdc import HdcError
        try:
            result = self.client.shell(serial, 'bm get -u', timeout_s=2)
        except (HdcError, OSError):
            return None
        lines = result.stdout.strip().splitlines() if result.ok else []
        value = lines[-1].strip().lower() if lines else ''
        if re.fullmatch('[0-9a-f]{64}', value) and len(set(value)) > 1:
            return hashlib.sha256(value.encode('ascii')).hexdigest()
        return None

    def _discovery_model(self, serial):
        result = self.client.shell(serial, 'param get const.product.model', timeout_s=2)
        return result.stdout.strip() if result.ok else None

    def prepare_usb_wireless(self, serial, identity):
        from perfcollectharmony.wireless import prepare_usb_wireless
        result = prepare_usb_wireless(self.client, serial, identity)
        if result['status'] != 'ready' or not result['identity_verified']:
            raise RuntimeError('USB 转无线未通过验证（' + result['reason'] +
                               '）。请保留 USB 连接，检查手机无线调试和网络。')
        return result['connect_key']

    def connect_endpoint(self, serial):
        from perfcollectharmony.wireless import TcpEndpoint, ExistingTcpConfig, TcpConnector
        try:
            endpoint = TcpEndpoint.parse(serial)
        except ValueError as exc:
            raise ValueError('请输入手机无线调试页面显示的 IP 地址和端口。') from exc
        scope = ExistingTcpConfig(endpoint, str(uuid.uuid4()))
        result = TcpConnector(self.client, enabled=True).connect(scope)
        if result['status'] != 'connected_target_observed':
            raise RuntimeError('无线连接失败，请核对手机无线调试开关、地址和端口。')
        return endpoint.connect_key

    def prepare(self, serial, expected_identity=None):
        self._wifi_selection = None
        self._app_snapshot = None
        if expected_identity and self._physical_identity(serial) != expected_identity:
            raise RuntimeError('设备身份已变化或无法核实，请重新选择连接。')
        self.close_warmup()
        self._device_info.pop(serial, None)
        result = self.adapter.preflight(serial, include_metadata=True)
        if result.get('status') != 'ready':
            raise RuntimeError('Harmony设备预检失败：' + str(result.get('failure') or result.get('status')))
        target = result['target']
        if target['connect_key'] != serial:
            raise RuntimeError('Harmony预检返回了不同设备')
        metadata = target.get('metadata') or {}
        ram = metadata.get('ram_nominal_gb') or {}
        transport = (metadata.get('transport') or {}).get('value')
        self._device_info[serial] = {
            'model': (metadata.get('model') or {}).get('value'),
            'system_version': (metadata.get('os') or {}).get('value'),
            **{k:(metadata.get(k) or {}).get('value') for k in ('cpu_hardware','cpu_count','screen_resolution','ram_total_bytes')},
            'connection':{'label': 'Wi-Fi' if transport == 'tcp' else transport or 'HDC',
                          'transport': 'wifi' if transport == 'tcp' else transport},
            'metadata': deepcopy(metadata),
        }
        nominal_gb = ram.get('value')
        if type(nominal_gb) is int and 1 <= nominal_gb <= 64 and ram.get('source') and not ram.get('reason'):
            self._device_info[serial].update(ram_nominal_gb=nominal_gb, ram_nominal_source=ram['source'])
        if transport == 'tcp':
            identity = expected_identity or self._physical_identity(serial)
            if identity:
                self._wifi_selection = (serial, identity)
        network = metadata.get('network_state')
        if (metadata.get('transport') or {}).get('value') == 'tcp':
            network = {'state': 'wifi', 'display_label': 'Wi-Fi', 'source': 'hdc_transport'}
        if not isinstance(network, dict):
            network = {'state': 'unknown', 'display_label': '网络未获取'}
        self._device_info[serial]['network_state'] = deepcopy(network)
        return serial

    def revalidate_connection(self, serial):
        info = self._device_info.get(serial)
        if not info:
            return self.prepare(serial)
        result = self.adapter.preflight(serial, include_metadata=False)
        target = result.get('target') or {}
        if result.get('status') != 'ready' or target.get('connect_key') != serial:
            self.reset()
            raise RuntimeError('Harmony设备连接复核失败：' + str(result.get('failure') or result.get('status')))
        old_transport = (info['metadata'].get('transport') or {}).get('value')
        new_transport = (target.get('metadata', {}).get('transport') or {}).get('value')
        if not new_transport or new_transport != old_transport:
            self.reset()
            return self.prepare(serial)
        return serial

    def prepare_ordinary_capture(self, serial, stop):
        from concurrent.futures import ThreadPoolExecutor
        from functools import partial
        device = self._device_info.get(serial)
        if self.capture_profile != 'app_recording' or device is None:
            self.revalidate_connection(serial)
            return self.collect
        # A snapshot taken during our own --help command looks like a competing collector.
        session = getattr(self, '_app_help', None)
        help_response = session.get(serial) if session is not None else None
        # Both reads address this exact HDC key. Use their results together only
        # if revalidation retained the prepared connection and metadata.
        with ThreadPoolExecutor(max_workers=1) as executor:
            query = executor.submit(self.adapter.recording_target_snapshot, serial, stop_event=stop)
            self.revalidate_connection(serial)
            if self._device_info.get(serial) is not device or stop.is_set():
                return self.collect
            snapshot = query.result()
        if snapshot.get('status') != 'complete':
            return self.collect
        return partial(self._collect_recording, startup_snapshot=snapshot, help_response=help_response)

    def _preparation_apps(self, serial, **options):
        selection = getattr(self, '_wifi_selection', None)
        if selection is None or selection[0] != serial:
            return self.adapter.apps(serial, **options)
        stop = options.get('stop_event')
        with self._wifi_query_lock:
            def check_selection():
                if self._wifi_selection is not selection or (stop and stop.is_set()):
                    raise RuntimeError('目标探测已取消，请重新选择连接。')
                if not selection[1]:
                    raise RuntimeError('设备身份无法核实，请重新选择连接。')

            check_selection()
            data = self.adapter.apps(serial, **options)
            if (data.get('failure') or {}).get('code') != 'device_unavailable':
                return data
            check_selection()
            self._app_snapshot = None
            try:
                self.connect_endpoint(serial)
            except RuntimeError:
                return data
            check_selection()
            if self._physical_identity(serial) != selection[1]:
                if self._wifi_selection is selection:
                    self._wifi_selection = (serial, None)
                raise RuntimeError('无线设备身份已变化或无法核实，请重新选择连接。')
            check_selection()
            return self.adapter.apps(serial, **options)

    def apps(self, serial):
        # Fresh scopes, no label cache: language/user identity is not verified.
        data = self._preparation_apps(serial, include_labels=True, include_installed=True,
                                 connection_scope=str(uuid.uuid4()),
                                 language_scope='device-current-unverified',
                                 user_scope='device-current-unverified')
        self._remember_apps(serial, data)
        evidence_path = None
        root = getattr(self, '_process_evidence_root', None)
        if root is not None:
            folder = root / str(uuid.uuid4())
            folder.mkdir(parents=True, exist_ok=False)
            evidence_path = self._save_process_evidence({'folder': folder}, 'app-labels.json', data)
        warnings = []
        for item in (data.get('warning'), data.get('failure')):
            if isinstance(item, dict):
                if item.get('code') == 'device_unavailable':
                    item = '所选设备的调试连接不可用。恢复连接后，请刷新应用列表。'
                else:
                    item = item.get('reason') or item.get('code') or '应用列表查询失败'
            if item:
                warnings.append(str(item))
        return {"ok": data["status"] == "complete", "apps": [
            {"pkg": a["package"], "label": a.get('display_name') or a.get('label') or a["package"],
             "label_metadata": a.get('label_metadata'), "foreground": a.get("foreground"),
             "running": a.get('running'), "pids": list(a.get('pids') or []),
             "capture_identity_supported": a.get('capture_identity_supported')}
            for a in data.get("apps", [])], "resolving": False,
            "error": "；".join(warnings), "warnings": warnings,
            "label_query": deepcopy(data.get('label_query')),
            "label_diagnostics": deepcopy(data.get('label_diagnostics')),
            "label_evidence_path": evidence_path,
            "listing_scope": data.get('listing_scope'),
            "catalog_count": data.get('catalog_count'), "running_count": data.get('running_count'),
            "application_notice": ('设备返回的应用目录；未运行的应用请先在手机打开，再重新探测。'
                if data.get('listing_scope') in ('installed_catalog','running_and_bm_label_catalog') else
                '本次仅取得运行中应用，设备应用目录未完整返回。')}

    def _remember_apps(self, serial, data):
        # Readiness needs identity only, not a second copy of the full bm evidence.
        self._app_snapshot = (serial, time.monotonic(), {
            'status': data.get('status'), 'apps': [
                {k:deepcopy(a.get(k)) for k in ('package','pids','capture_identity_supported')}
                for a in data.get('apps',[])]})

    def application_readiness(self, serial, package, stop, *, force=False):
        if stop.is_set():
            return {'ok':False,'notice':'目标探测已取消。'}
        snapshot = getattr(self, '_app_snapshot', None)
        if (not force and snapshot and snapshot[0] == serial and 0 <= time.monotonic()-snapshot[1] < 5
                and any(a.get('package') == package and (a.get('pids') or a.get('capture_identity_supported') is False)
                        for a in snapshot[2].get('apps', []))):
            data = snapshot[2]
        else:
            data = self._preparation_apps(serial, stop_event=stop, include_labels=False)
            self._remember_apps(serial, data)
        if stop.is_set():
            return {'ok':False,'notice':'目标探测已取消。'}
        if data.get('status') != 'complete':
            if isinstance(data.get('failure'), dict) and data['failure'].get('code') == 'device_unavailable':
                return {'ok':False,'notice':'所选调试连接已离线。请先恢复连接，再重新探测。'}
            return {'ok':False,'notice':'应用进程读取失败，请重新探测。'}
        app = next((a for a in data.get('apps',[]) if a.get('package') == package), None)
        if app and app.get('capture_identity_supported') is False:
            return {'ok':False,'notice':'此目录条目的采集身份格式尚未支持，不能开始采集。'}
        if not app or not app.get('pids'):
            return {'ok':False,'running':False,'notice':'尚未发现该应用的运行主进程。请先在手机打开应用，再点击「重新探测」。'}
        return {'ok':True,'running':True,'notice':'已观察到应用主进程；开始采集时会再次校验身份。'}

    def configure_capture_output(self, path):
        self._capture_path = Path(path)

    def _pack_closed_spool(self, session_id, payload):
        from perfcollect.storage.capture_storage import compress_closed_file
        archive = payload.get('spool_archive') or {}
        normal_stop = payload.get('status') == 'complete' or (
            payload.get('status') == 'cancelled' and payload.get('termination_kind') == 'user_stop')
        transport = payload.get('transport') or (payload.get('owned_probe') or {}).get('transport') or {}
        if (not normal_stop or payload.get('remote_cleanup') != 'owned_exit_observed'
                or transport.get('local_process_reaped') is not True
                or archive.get('physical_raw_bytes') != archive.get('indexed_raw_bytes')
                or archive.get('session_id') != session_id
                or archive.get('format') != 'harmony-owned-spool-archive-v1'
                or archive.get('directory') != 'owned-raw'):
            return
        folder = self._capture_path.parent / 'owned-raw'
        if folder.resolve() != self._capture_path.parent.resolve()/'owned-raw':
            return
        # The spool has closed. Publish its final representation before history
        # can observe the session_end receipt and resolve a physical filename.
        for entry in archive['files']:
            if entry['file'] in ('owned-raw/raw.bin', 'owned-raw/segments.jsonl'):
                compress_closed_file(self._capture_path.parent / entry['file'],
                                     expected_bytes=entry['bytes'], expected_sha256=entry['sha256'])

    def _collect_owned(self, session_id, serial, package, emit, stop):
        from dataclasses import asdict
        generation = str(uuid.uuid4())
        if not hasattr(self, '_capture_path'):
            raise RuntimeError('受控采集原文目录未配置。')
        native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        if stop.is_set():
            raise RuntimeError('采集已取消，未启动设备命令。')
        help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        scope = {'folder':self._capture_path.parent / ('preparation-'+generation)}
        scope['folder'].mkdir(exist_ok=False)
        self._save_process_evidence(scope,'app-processes.json',native)
        self._save_process_evidence(scope,'help.json',asdict(help_response))
        prepared = self.adapter.prepare_app_owned(native,session_id,serial,package,
            help_response=help_response,connection_generation=generation,timeout_s=90,idle_timeout_s=5,
            **{'include_'+name:True for name in ('temperature','fps','network','gpu')
               if getattr(self,'_include_'+name,False)})
        self._save_process_evidence(scope,'prepared.json',prepared)
        def forward(event):
            self._require_single_point(event)
            if event['event'] == 'session_info':
                event=deepcopy(event)
                event['payload'].update(public_capture_route='controlled_app_owned_n60',
                    public_capture_window=self.default_capture_window,public_notice=self.capture_notice,
                    host_selection_evidence=native,app_help_evidence=asdict(help_response))
            elif event['event'] == 'session_end':
                self._pack_closed_spool(session_id, event['payload'])
            return emit(event)
        return self.adapter.collect_app_owned(prepared,forward,stop,
            spool_directory=self._capture_path.parent/'owned-raw',apps_response=native,
            help_response=help_response,authorized=True,allow_unverified_remote_stop=True)

    def _collect_recording(self, session_id, serial, package, emit, stop, *, startup_snapshot=None, help_response=None):
        from dataclasses import asdict
        if not hasattr(self, '_capture_path'):
            raise RuntimeError('采集原文目录未配置。')
        generation = str(uuid.uuid4())
        if stop.is_set():
            raise RuntimeError('采集已取消，未启动设备命令。')
        session = getattr(self, '_app_help', None)
        if help_response is None:
            help_response = session.get(serial) if session is not None else self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        if stop.is_set():
            raise RuntimeError('采集已取消，未启动设备命令。')
        scope = {'folder':self._capture_path.parent / ('preparation-'+generation)}
        scope['folder'].mkdir(exist_ok=False)
        self._save_process_evidence(scope,'help.json',asdict(help_response))
        native = startup_snapshot
        if native is None:
            native = self.adapter.recording_target_snapshot(serial, stop_event=stop)
        if stop.is_set():
            raise RuntimeError('采集已取消，未启动设备命令。')
        self._save_process_evidence(scope,'app-processes.json',native)
        prepared = self.adapter.prepare_app_recording(native,session_id,serial,package,
            **({'wechat_game': True, 'stop_event': stop} if package == 'com.tencent.wechat' else {}),
            help_response=help_response,connection_generation=generation,
            **{'include_'+name:True for name in ('temperature','fps','network','gpu')
               if getattr(self,'_include_'+name,False)})
        self._save_process_evidence(scope,'prepared.json',prepared)
        def forward(event):
            self._require_single_point(event)
            if event['event'] == 'session_info':
                event=deepcopy(event)
                event['payload'].update(public_capture_route='app_recording',
                    public_capture_window=self.default_capture_window,public_notice=self.capture_notice,
                    host_selection_evidence=native,app_help_evidence=asdict(help_response))
            elif event['event'] == 'session_end':
                self._pack_closed_spool(session_id, event['payload'])
            return emit(event)
        return self.adapter.collect_app_recording(prepared,forward,stop,
            spool_directory=self._capture_path.parent/'owned-raw',apps_response=native,
            help_response=help_response,authorized=True)

    def collect(self, session_id, serial, package, emit, stop):
        if getattr(self,'capture_profile','app_window') == 'app_recording':
            return self._collect_recording(session_id, serial, package, emit, stop)
        if getattr(self,'capture_profile','app_window') == 'owned_n60':
            return self._collect_owned(session_id, serial, package, emit, stop)
        from perfcollectharmony.app_window import prepare_app_window, collect_app_window
        from dataclasses import asdict
        generation = str(uuid.uuid4())
        root = getattr(self, '_process_evidence_root', None)
        if root is None:
            raise RuntimeError('应用预检证据目录未配置。')
        scope = {'folder': root / generation}
        scope['folder'].mkdir(parents=True, exist_ok=False)
        native = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        self._save_process_evidence(scope, 'app-processes.json', native)
        if stop.is_set():
            raise ValueError('采集已取消。')
        request_options = {'include_'+name:True for name in ('temperature','fps','network','gpu')
                           if getattr(self,'_include_'+name,False)}
        window = deepcopy(self.default_capture_window)
        request = prepare_app_window(native, session_id, serial, package,
            connection_generation=generation, rounds=window['rounds'], timeout_s=window['timeout_s'], idle_timeout_s=5,
            **request_options)
        help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        self._save_process_evidence(scope, 'help.json', asdict(help_response))
        def forward(event):
            self._require_single_point(event)
            if event['event'] == 'session_info':
                event = deepcopy(event)
                event['payload'].update(public_capture_route='ordinary_app_window',
                    public_capture_window=window,
                    host_selection_evidence=native,
                    app_help_evidence=asdict(help_response),
                    public_notice=f"普通应用{window['rounds']}轮CPU/内存短测，收到{window['rounds']}轮后自动结束，可提前停止；不代表全部指标或设备端停止已验证" +
                        ('；已显式请求可选指标，采集参数组合尚未经真机验证；未知单位与范围保持，缺失不补零' if request_options else ''))
            return emit(event)
        return collect_app_window(self.adapter, request, forward, stop, apps_response=native,
            help_response=help_response, authorized=True, allow_unverified_remote_stop=True)

    def collect_hosted_scene(self, session_id, serial, package, scene, emit, stop):
        from perfcollectharmony.hosted_target import select_host_binding, HostedLifecycle, collect_hosted
        # Never bind from the simplified UI list or an old preparation snapshot.
        native_apps = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        if stop.is_set():
            raise RuntimeError('宿主绑定已取消，未开始采样。')
        binding = select_host_binding(native_apps, session_id, serial, package)
        lifecycle = HostedLifecycle(scene_ref=scene)
        lifecycle.mark('enter_mini_program', scene)
        request = self.request_type(session_id, serial, package, duration_s=0)
        def forward(event):
            if event['event'] == 'session_info':
                event = deepcopy(event)
                event['payload']['host_selection_evidence'] = native_apps
            return emit(event)
        return collect_hosted(self.adapter, request, binding, lifecycle, forward, stop)

    def collect_stream_probe(self, session_id, serial, package, emit, stop, scene=None):
        from perfcollectharmony.hosted_target import select_host_binding
        from perfcollectharmony.stream_capture import StreamRequest
        native_apps = self.adapter.apps(serial, stop_event=stop, include_labels=False)
        binding = select_host_binding(native_apps, session_id, serial, package)
        if stop.is_set():
            raise RuntimeError('逐样本验证已取消。')
        help_response = self.client.shell(serial, 'SP_daemon --help', timeout_s=10)
        request = StreamRequest(session_id, serial, package, binding.selected_pid,
                                rounds=5, timeout_s=25, idle_timeout_s=5,
                                connection_generation=str(uuid.uuid4()))
        def forward(event):
            self._require_single_point(event)
            if event['event'] == 'session_info':
                event = deepcopy(event)
                event['payload'].update(public_capture_route='finite_stream_probe',
                    host_selection_evidence=native_apps,
                    hosted_target={'requested_scene_ref':scene, 'mini_program_attribution':'unknown'},
                    public_notice='5轮CPU/内存及增量到达验证；不代表小程序独立归属或设备端停止已验证')
            return emit(event)
        return self.adapter.probe_stream(request, forward, stop, apps_response=native_apps,
                                         help_response=help_response, authorized=True)
