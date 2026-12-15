"""Shared iOS discovery, source admission and durable worker ownership."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

from perfcollect.adapters.ios.ios_continuous_contract import MANUAL_READY_FORMAT, SOURCES, parent_deadline_seconds, validate_request
from perfcollect.adapters.ios.ios_continuous_pins import PINS
from perfcollect.adapters.ios.ios_device_specs import nominal_ram
from perfcollect.adapters.ios.ios_public_sidecars import public_tails
from platform_paths import COLLECTOR_DIR, platform_root, use_backend_source


def verify_sources(root):
    for name, expected in PINS.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError('iOS continuous source version mismatch: ' + name)


def validate_worker_policy(request):
    request = validate_request(request)
    if request['continuous'].get('frame_source') != 'coreprofile_system_graphics':
        raise ValueError('Public iOS worker requires CoreProfile continuous capture')
    return request


def final_error(receipt, stderr=''):
    if receipt.get('status')!='returned':return (receipt.get('error') or {}).get('reason','iOS worker未完整返回')
    if receipt.get('unsettled'):return 'iOS worker仍有未结束任务'
    if any(item.get('status')!='closed' for item in receipt.get('cleanup',[])):return 'iOS外层资源关闭失败'
    wire=receipt.get('wire_budget',{})
    if wire.get('events_omitted') or wire.get('relay',{}).get('events_omitted'):return 'iOS关闭审计记录不完整'
    if wire.get('budget_error') or wire.get('budget_rejection'):return 'iOS通信预算拒绝'
    if any(e.get('kind')=='reader_exception' for e in wire.get('events',[])):return 'iOS底层读连接异常'
    if any(x in stderr.lower() for x in ('unprocessed message','traceback (most recent call last)','reader exiting with error')):return 'iOS worker日志记录了异常'
    return None


def _drain_diagnostics(pipe, output, limit=4*1024**2):
    # Drain to EOF even when the retained file is full; a verbose DTX close
    # must not deadlock the worker or preempt its authoritative result.
    markers=(b'unprocessed message', b'traceback (most recent call last)', b'reader exiting with error')
    tail=b''; seen=set(); saved=0; omitted=0
    while chunk:=pipe.read(32768):
        scan=tail+chunk.lower()
        seen.update(marker for marker in markers if marker in scan)
        tail=scan[-64:]
        retained=chunk[:max(0,limit-256-saved)]
        output.write(retained);saved+=len(retained);omitted+=len(chunk)-len(retained)
    if omitted:
        output.write(b'\n[diagnostic bytes omitted: '+str(omitted).encode()+b'; markers: '+b', '.join(sorted(seen))+b']\n')


class IOSWorkerDeadline(TimeoutError):
    def __init__(self, stop_reason):
        self.stop_reason = stop_reason
        super().__init__('iOS owned worker deadline: ' + stop_reason)


def _worker_interpreter(python, env):
    if os.name != 'nt':
        return python
    config = python.parent.parent / 'pyvenv.cfg'
    if python.parent.name.lower() != 'scripts' or not config.is_file():
        return python
    # A Windows venv redirector has a different PID from the actual interpreter.
    # Launch the base directly while preserving CPython's venv path initialization.
    if python.resolve() == Path(sys.executable).resolve():
        base = Path(sys._base_executable)
    else:
        home = ''
        for line in config.read_text(encoding='utf-8-sig').splitlines():
            name, _, value = line.partition('=')
            if name.strip().lower() == 'home':
                home = value.strip()
                break
        if not Path(home).is_absolute():
            raise ValueError('iOS虚拟环境缺少有效的基础解释器路径')
        base = Path(home) / python.name
    if not base.is_file() or base.resolve() == python.resolve():
        raise ValueError('iOS虚拟环境基础解释器不可用')
    env['__PYVENV_LAUNCHER__'] = str(python.absolute())
    return base


class OwnedWorkerProcess:
    """One child PID and bounded stdout/stderr readers, transferred with its pipes."""

    def __init__(self, arguments, stderr, python=None):
        python = Path(python or os.environ.get('PERFCOLLECT_IOS_PYTHON') or sys.executable)
        if not python.is_file():
            raise ValueError('iOS专用解释器未准备')
        env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'}
        python = _worker_interpreter(python, env)
        self.messages = queue.Queue(maxsize=2)
        self.reader_done = threading.Event()
        self._write_lock = threading.Lock()
        self.process = subprocess.Popen(
            [str(python), '-B', str(COLLECTOR_DIR / 'ios_continuous_worker.py'), *arguments],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            env=env, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.diagnostics = threading.Thread(target=_drain_diagnostics,
            args=(self.process.stderr.buffer, stderr), daemon=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        try:
            self.diagnostics.start()
            self.reader.start()
        except BaseException:
            self.close()
            raise

    def _offer(self, message):
        while not self.reader_done.is_set():
            try:
                self.messages.put(message, timeout=.1)
                return
            except queue.Full:
                pass

    def _read(self):
        limit = 1024**2
        try:
            while line := self.process.stdout.readline(limit + 2):
                if len(line.encode('utf-8')) > limit:
                    raise ValueError('iOS IPC line budget')
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError('Invalid iOS IPC message')
                self._offer(message)
        except BaseException as exc:
            self._offer(exc)
        finally:
            self._offer(None)

    def send(self, message):
        line = json.dumps(message, ensure_ascii=False, allow_nan=False) + '\n'
        if len(line.encode('utf-8')) > 64 * 1024:
            raise ValueError('iOS IPC control byte budget')
        with self._write_lock:
            self.process.stdin.write(line)
            self.process.stdin.flush()

    def close(self):
        self.reader_done.set()
        if self.process.poll() is None:
            with suppress(ProcessLookupError):
                self.process.kill()
            self.process.wait(timeout=3)
        for thread in (self.reader, self.diagnostics):
            if thread.ident is not None:
                thread.join(timeout=2)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            with suppress(OSError):
                stream.close()


@contextmanager
def _capture_worker(folder, request_file, stop, warmup, python=None):
    with (folder/'stderr.log').open('wb') as stderr:
        worker = warmup.claim(request_file, stop) if warmup is not None else None
        reused = worker is not None
        if worker is None:
            if warmup is not None and stop.is_set():
                raise IOSWorkerDeadline('cancelled_before_start')
            worker = OwnedWorkerProcess([str(request_file)], stderr, python=python)
        try:
            yield worker
        except IOSWorkerDeadline:
            raise
        except Exception:
            if reused and worker.process.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired):
                    worker.send({'stop': True})
                    worker.process.wait(timeout=10)
            raise
        finally:
            worker.close()
            if reused:
                stderr.write(warmup.diagnostics.getvalue())


def run_worker(root, serial, app_id, folder, stop, *, continuous_request, on_point, on_selected,
               on_temperature=None, on_network_state=None, warmup=None, connection_type='USB', remote_pairing_endpoint=None):
    if (connection_type == 'RemotePairing') != (remote_pairing_endpoint is not None):
        raise ValueError('RemotePairing requires a dedicated endpoint')
    if connection_type not in ('USB','Network','RemotePairing') or (
            warmup is not None and (connection_type != warmup.connection_type or
                                    remote_pairing_endpoint != warmup.endpoint)):
        raise ValueError('Invalid iOS worker connection or warmup route')
    continuous_request=validate_worker_policy(continuous_request)
    policy = continuous_request['continuous']
    timed_seconds = parent_deadline_seconds(continuous_request)
    manual = timed_seconds is None
    shutdown_grace = sum(policy[k] for k in ('stop_grace_s', 'derive_grace_s', 'finalize_grace_s', 'parent_reap_grace_s'))
    verify_sources(root)
    folder=Path(folder).resolve();folder.mkdir(parents=True,exist_ok=False)
    request={'mode':'capture','ios_source':str(root),'serial':serial,'app_id':app_id,
             'output':str(folder/'source'),'result_file':str(folder/'result.json'),
             'target_mode':'bundle_main','continuous_request':continuous_request,'connection_type':connection_type}
    wireless_python = None
    if connection_type == 'RemotePairing':
        request['remote_pairing_endpoint'] = dict(remote_pairing_endpoint)
        from perfcollect.adapters.ios.ios_wireless_workspace import wireless_python as resolve_wireless_python
        wireless_python = str(resolve_wireless_python())
    if on_temperature is not None:
        request['temperature_enabled']=True
        request['temperature_interval_s']=2
    if on_network_state is not None and connection_type != 'RemotePairing':
        request['network_state_enabled']=True
    request_file = folder/'request.json'
    request_file.write_text(json.dumps(request,ensure_ascii=False),encoding='utf-8')
    point_limit=policy['limits']['max_points']
    tails = public_tails(root, folder / 'source', on_temperature,
                        on_network_state if request.get('network_state_enabled') else None)
    with ThreadPoolExecutor(max_workers=max(1, len(tails)), thread_name_prefix='ios-journal') as pool, \
            _capture_worker(folder, request_file, stop, warmup, wireless_python) as worker:
        process, messages = worker.process, worker.messages
        started=time.monotonic()
        deadline = None if manual else started + timed_seconds
        startup_deadline = started + policy['startup_timeout_s']
        progress_deadline = None
        forced_stop_reason = None
        deadline_reason = 'worker_deadline'
        ready = finished = stop_sent = target_accepted = False
        expected = 0
        while True:
            now = time.monotonic()
            if deadline is not None and now > deadline:
                raise IOSWorkerDeadline(deadline_reason)
            if not finished and not stop_sent and not stop.is_set():
                if not (ready if manual else expected) and now > startup_deadline:
                    forced_stop_reason = 'startup_timeout'
                elif progress_deadline is not None and now > progress_deadline:
                    forced_stop_reason = 'worker_progress_timeout'
            if not finished and not stop_sent and (stop.is_set() or forced_stop_reason) and process.poll() is None:
                process.stdin.write('{"stop":true}\n');process.stdin.flush();stop_sent=True
                deadline = min(deadline, now + shutdown_grace) if deadline is not None else now + shutdown_grace
                deadline_reason = forced_stop_reason or 'worker_stop_timeout'
            if target_accepted and not finished:
                for tail in tails:
                    tail.poll(pool)
            try:message=messages.get(timeout=.1)
            except queue.Empty:continue
            if message is None:break
            if isinstance(message,BaseException):raise message
            if finished:
                raise ValueError('iOS worker sent data after terminal message')
            if 'owned_target' in message:
                if target_accepted or on_selected(message['owned_target']) is not True:
                    raise ValueError('Invalid iOS owned target')
                target_accepted=True
                process.stdin.write('{"target_ack":true}\n');process.stdin.flush()
            elif 'ready' in message:
                expected_ready = {'format': MANUAL_READY_FORMAT, 'run_id': policy['run_id'],
                                  'required_sources': [name for name in SOURCES if policy['sources'][name]['required']]}
                if not manual or ready or not target_accepted or message != {'ready': expected_ready}:
                    raise ValueError('Invalid iOS manual ready event')
                ready = True
                # Let the source idle detector and normal close report first.
                progress_deadline = time.monotonic() + policy['progress_timeout_s'] + shutdown_grace
                process.stdin.write('{"ready_ack":true}\n');process.stdin.flush()
            elif 'point' in message:
                if not target_accepted:raise ValueError('iOS point before target')
                if message.get('seq')!=expected or expected>=point_limit:raise ValueError('iOS IPC point sequence')
                if on_point(message['point']) is not True:raise ValueError('Public receiver rejected point')
                process.stdin.write(json.dumps({'ack':expected})+'\n');process.stdin.flush();expected+=1
                if ready:
                    progress_deadline = time.monotonic() + policy['progress_timeout_s'] + shutdown_grace
            elif message == {'finished': True}:
                finished = True
                closing = time.monotonic() + 3
                if deadline is None or closing < deadline:
                    deadline = closing
                    deadline_reason = 'worker_reap_timeout'
            else:
                raise ValueError('Unknown iOS worker message')
        try:
            process.wait(timeout=3 if deadline is None else max(.1, min(3, deadline-time.monotonic())))
        except subprocess.TimeoutExpired as exc:
            raise IOSWorkerDeadline(deadline_reason if deadline is not None else 'worker_reap_timeout') from exc
        if process.returncode:raise RuntimeError('iOS worker失败，请查看原始诊断日志')
        # The device owner has closed its sources. Reconcile every enabled
        # journal with its seal before reporting success, even after live lag.
        tail_errors = []
        for tail in tails:
            try:
                tail.finish()
            except (ValueError, OSError, RuntimeError) as exc:
                tail_errors.append(f'{tail.name}: {exc}')
    if not (folder/'result.json').is_file():raise ValueError('Missing iOS worker result')
    if (folder/'result.json').stat().st_size>4*1024**2:raise ValueError('Worker result exceeds bound')
    result=json.loads((folder/'result.json').read_text(encoding='utf-8'))
    if tail_errors:
        result['public_sidecar_errors'] = tail_errors
    if warmup is not None:
        if warmup.status()['status'] == 'claimed':
            if (result.get('warmup') or {}).get('worker_pid') != process.pid:
                raise ValueError('iOS worker did not prove reuse of the claimed DVT connection')
        else:
            result['warmup'] = {'reused': False, 'fallback': warmup.status()}
    watchdog_errors = {'startup_timeout': 'iOS持续多源启动超时',
                       'worker_progress_timeout': 'iOS采集未继续确认新样本'}
    error = watchdog_errors.get(forced_stop_reason) or final_error(result,(folder/'stderr.log').read_text(encoding='utf-8',errors='replace'))
    if tail_errors:
        error = error or 'iOS 辅助指标封口核对失败：' + '；'.join(tail_errors)
    if forced_stop_reason:
        result['public_owner_stop_reason'] = forced_stop_reason
    if manual and not ready and not stop_sent and not error and (result.get('result',{}).get('continuous') or {}).get('status') in ('completed','degraded','stopped'):
        error = 'Manual iOS worker returned without readiness acknowledgement'
    result['public_owner_error']=error
    return result


DEVICE_INFO_TIMEOUT_S = 15
WORKSPACE_PREPARE_TIMEOUT_S = 30


def _market_name(product_type):
    if not product_type:
        return None
    try:
        from pymobiledevice3.irecv_devices import IRECV_DEVICES
    except ImportError:
        return None
    return next((item.display_name for item in IRECV_DEVICES if item.product_type == product_type), None)


class IOSRuntimeRequired(RuntimeError):
    preparation_action = 'prepare_ios_usb'


class IOSBackend:
    """Device preparation shared by the public iOS capture bridge."""

    def __init__(self, adapter=None, *, production=False, environment_checker=None):
        source = os.environ.get('PERFCOLLECT_IOS_SOURCE')
        self._ios_source = Path(source) if source else platform_root('ios')
        self._adapter_injected = adapter is not None
        self._environment_checker = environment_checker
        self._environment = None
        if adapter is None:
            if source or (self._ios_source / 'src' / 'perfcollectios').is_dir():
                use_backend_source(self._ios_source, 'perfcollectios')
            try:
                from perfcollectios import IOSAdapter
            except ImportError as exc:
                raise RuntimeError('iOS后端未安装；请配置PERFCOLLECT_IOS_SOURCE') from exc
            if production:
                from perfcollectios import diagnose_environment
                from perfcollectios.pmd_transport import PymobiledeviceTransport
                self._environment_checker = environment_checker or diagnose_environment
                adapter = IOSAdapter(PymobiledeviceTransport())
            else:
                adapter = IOSAdapter()
        self.adapter = adapter
        self.execution = getattr(adapter.transport, 'execution', 'unknown')
        self._device_info = {}
        self._discovery_models = {}
        self._discovery_versions = {}

    def configure_capture_output(self, path):
        self._capture_path = Path(path)

    def reset(self):
        self._device_info.clear()
        self._environment = None
        invalidate_apps = getattr(self.adapter.transport, 'invalidate_apps', None)
        if callable(invalidate_apps):
            invalidate_apps()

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
            raise IOSRuntimeRequired('iOS运行环境未就绪（不是未检测到手机）：' + details +
                               '。当前解释器：' + executable +
                               '。请打开 PerfCollect.exe，在桌面工作台选择 iOS 后点击「准备 iOS 环境」。')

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
        result = self.adapter.discover(timeout_s=10)
        evidence = result.get('evidence')
        if (not result.get('ok') and isinstance(evidence, dict)
                and evidence.get('worker_error_type') == 'ConnectionFailedToUsbmuxdError'):
            raise RuntimeError('无法连接电脑上的 Apple 设备服务。请安装或打开「Apple 设备」，'
                               '确认能识别已解锁并信任电脑的设备后重试。')
        self._checked(result)
        # Preserve synthetic/unavailable states; never present a fixture as a phone.
        rows = [{**d, 'serial': d.get('connection_key') or d.get('device_id') or d.get('serial'),
                 'identity': d.get('device_id') if self.execution == 'device_capture' else None,
                 'state': 'device' if self.execution == 'device_capture' and d.get('state') == 'discovered' else d.get('state'),
                 'discovery_state': d.get('state'), 'performance_ready': False}
                for d in result['devices']]
        from perfcollect.devices.device_models import populate_models
        populate_models(rows, self._discovery_models, self._discovery_model)
        online = {row['serial'] for row in rows if row['state'] == 'device'}
        for serial in self._discovery_versions.keys() - online:
            del self._discovery_versions[serial]
        for row in rows:
            version = row.get('os_version') or self._discovery_versions.get(row['serial'])
            if version:
                row['os_version'] = version
            if not row.get('market_name'):
                row['market_name'] = _market_name(row.get('model'))
        return rows

    def _discovery_model(self, serial):
        transport = self.adapter.transport
        discovery = getattr(transport, 'discovery', transport)
        runner = getattr(discovery, 'runner', None)
        if runner is None:
            return None
        reply = runner.run('trust_status', serial, None, threading.Event(), DEVICE_INFO_TIMEOUT_S)
        device = reply['data']['device']
        if device.get('device_id') == serial:
            self._discovery_versions[serial] = device.get('os_version')
            return device.get('model')

    def prepare(self, serial):
        self._device_info.pop(serial, None)
        self._check_environment(refresh=True)
        if self._adapter_injected and getattr(self.adapter.transport,'connection_type',None) != 'RemotePairing':
            result = self._checked(self.adapter.preflight(serial, timeout_s=30))
        else:
            result = self._checked(self.adapter.transport.prepare_workspace(
                serial, threading.Event(), 40 if self._is_remote_pairing() else WORKSPACE_PREPARE_TIMEOUT_S))
            if result.get('paired') is not True or (result.get('device') or {}).get('device_id') != serial:
                raise ValueError('iOS 所选设备身份或配对状态未确认')
        device = result.get('device') or {}
        self._device_info[serial] = {'model':device.get('model'), 'system_version':device.get('os_version'),
                                     'market_name':_market_name(device.get('model')),
                                     **nominal_ram(device.get('model')),
                                     **{k:device.get(k) for k in ('cpu_hardware','cpu_count','screen_resolution','ram_total_bytes')},
                                     'connection':{'label':'Wi-Fi' if device.get('transport') == 'remote_pairing' else device.get('transport') or 'USB'},
                                     'metadata':deepcopy(device)}
        if 'apps_error' in result:
            self._device_info[serial]['apps_error'] = deepcopy(result['apps_error'])
        network=(device.get('fields') or {}).get('network_status') or {}
        labels={'wifi':('paired_usbmux_network_transport','Wi-Fi'),
                'cellular':('cellular_traffic_with_wifi_unassociated','移动网络'),
                'wifi_link_active':('wifi_link_state_only','Wi-Fi 链路已连接'),
                'wifi_link_inactive':('wifi_link_state_only','Wi-Fi 链路未连接'),
                'wifi_associated':('wifi_association_only','Wi-Fi 已连接'),
                'wifi_not_associated':('wifi_association_only','Wi-Fi 未连接')}
        if device.get('transport') == 'remote_pairing':
            self._device_info[serial]['network_state'] = {'state':'wifi','display_label':'Wi-Fi','source':'selected_connection'}
            return serial
        label=labels.get(network.get('value'))
        if (network.get('availability')=='supported' and label
                and network.get('semantics')==label[0]):
            self._device_info[serial]['network_state']={'display_label':label[1],
                'source':network.get('source'),'observed_at':deepcopy(network.get('observed_at')),
                  'semantics':label[0]}
            self._device_info[serial]['network_state']['state']=network['value']
        else:
            self._device_info[serial]['network_state']={'state':'unknown','display_label':'网络未获取'}
        return serial

    def _is_remote_pairing(self):
        return getattr(self.adapter.transport, 'connection_type', None) == 'RemotePairing'

    def revalidate_connection(self, serial):
        """Check selected connection and existing trust without refreshing metadata or apps."""
        self._check_environment()
        transport = self.adapter.transport
        connection_type = getattr(transport, 'connection_type', None)
        prepared = (self._device_info.get(serial) or {}).get('metadata') or {}
        revalidate = getattr(transport, 'revalidate_connection', None)
        if connection_type not in ('USB', 'Network', 'RemotePairing') or not callable(revalidate):
            raise RuntimeError('iOS 已选连接缺少身份复核能力')
        expected = 'remote_pairing' if connection_type == 'RemotePairing' else connection_type.lower()
        if prepared.get('transport') not in (None, expected):
            raise RuntimeError('iOS 已选连接方式已变更，请重新准备设备')
        if self._revalidate_owned_connection(serial, connection_type):
            return serial
        reply = revalidate(serial, threading.Event(), 30 if self._is_remote_pairing() else DEVICE_INFO_TIMEOUT_S)
        if reply.get('code') == 'timeout' and not reply.get('ok'):
            raise TimeoutError(f'iOS {connection_type} 启动前设备身份复核超时')
        result = self._checked(reply)
        device = result.get('device') or {}
        if (result.get('paired') is not True or device.get('device_id') != serial
                or device.get('transport') != expected):
            raise RuntimeError('iOS 已选连接的设备身份或配对状态未确认')
        return serial

    def _revalidate_owned_connection(self, serial, connection_type):
        return False

    def validate_target(self, serial, package, stop):
        self._check_environment()
        if stop.is_set():
            raise ValueError('已取消')

    def apps(self, serial):
        self._check_environment()
        return self.adapter.apps(serial, timeout_s=40 if self._is_remote_pairing() else 15)

    def refresh_apps(self, serial):
        self._check_environment()
        transport = self.adapter.transport
        if not self._adapter_injected or self._is_remote_pairing():
            return transport.apps(serial, threading.Event(), 40 if self._is_remote_pairing() else 15, force=True)
        invalidate_apps = getattr(transport, 'invalidate_apps', None)
        if callable(invalidate_apps):
            invalidate_apps(serial)
        return self.adapter.apps(serial, timeout_s=40 if self._is_remote_pairing() else 15)
