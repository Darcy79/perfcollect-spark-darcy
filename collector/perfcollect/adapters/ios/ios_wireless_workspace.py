"""Desktop routing for previously paired iPhones with a known service address."""
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import Future
from functools import lru_cache

from platform_paths import platform_root, use_backend_source


@lru_cache(maxsize=4)
def _lock_digest(path, mtime_ns, size):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wireless_python():
    configured = os.environ.get('PERFCOLLECT_IOS_WIRELESS_PYTHON')
    if configured:
        return Path(configured)
    source = platform_root('ios')
    runtime = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'PerfCollect/runtimes/ios-wireless-py314'
    python = runtime / 'Scripts/python.exe'
    if python.is_file():
        lock = source / 'deployment/requirements-windows-ios-py314.lock'
        try:
            stamp = lock.stat()
            if (runtime / 'ready.sha256').read_text(encoding='ascii').strip() == _lock_digest(
                    lock, stamp.st_mtime_ns, stamp.st_size):
                return python
        except (OSError, UnicodeError):
            pass
    return source / '.venv-ios-wireless/Scripts/python.exe'


def endpoint_file():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'PerfCollect/ios-wireless-endpoints.json'


def known_endpoints():
    try:
        data = json.loads(endpoint_file().read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_cache_lock = threading.Lock()


def remember_endpoint(serial, endpoint):
    with _cache_lock:
        _write_endpoint(serial, endpoint)


def _write_endpoint(serial, endpoint):
    path = endpoint_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    records = known_endpoints()
    if records.get(serial) == endpoint:
        return
    records[serial] = endpoint
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as f:
        json.dump(records, f)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def discover_routes(serial=None, *, pair=False):
    use_backend_source(platform_root('ios'), 'perfcollectios')
    from perfcollectios.pmd_transport import BoundedWorkerRunner
    python = (os.environ.get('PERFCOLLECT_IOS_PYTHON') or sys.executable) if serial else wireless_python()
    options = {}
    if serial:
        previous = known_endpoints().get(serial)
        port = previous.get('port') if isinstance(previous, dict) else None
        options['candidate_port'] = port if type(port) is int and 0 < port <= 65535 else 49152
    runner = BoundedWorkerRunner(command=(str(python), '-m', 'perfcollectios.pmd_worker'),
                                 request_options=options,
                                 connection_type='USB' if serial else 'RemotePairing')
    operation = 'discover_remote_pairing'
    if serial:
        operation = 'prepare_remote_pairing_usb' if pair else 'observe_remote_pairing_usb'
    reply = runner.run(operation, serial, None, threading.Event(), 60 if pair else 38 if serial else 12)
    data = reply['data']
    routes = {r['udid']: {'host': r['host'], 'port': r['port']} for r in data['endpoints']}
    if serial and serial not in routes:
        for row in data.get('unverified_candidates', []):
            if row.get('udid') != serial:
                continue
            endpoint = {'host': row['host'], 'port': row['port']}
            if verified_device(serial, endpoint):
                routes[serial] = endpoint
                break
    return routes


def verified_device(serial, endpoint):
    from perfcollectios.transport import TransportError
    try:
        backend = remote_backend(serial, endpoint)
        result = backend.adapter.transport.revalidate_connection(serial, threading.Event(), 12)
    except (OSError, ValueError, TransportError):
        return None
    device = result.get('device') or {}
    if result.get('ok') and result.get('paired') and device.get('device_id') == serial:
        return device
    return None


def remote_backend(serial, endpoint):
    use_backend_source(platform_root('ios'), 'perfcollectios')
    from perfcollectios import IOSAdapter
    from perfcollectios.pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
    from perfcollectios.remote_pairing import validate_endpoint
    from perfcollect.adapters.ios.ios_continuous_backend import IOSContinuousBackend
    validate_endpoint(serial, endpoint)
    runner = BoundedWorkerRunner(command=(str(wireless_python()), '-m', 'perfcollectios.pmd_worker'),
                                 connection_type='RemotePairing',
                                 request_options={'remote_pairing_endpoint': endpoint})
    return IOSContinuousBackend(IOSAdapter(PymobiledeviceTransport(runner, connection_type='RemotePairing')))


class IOSWirelessWorkspace:
    prefix = 'remote-pairing:'

    def __init__(self):
        self.checked = {}
        self.next_discovery = 0
        self.discovered = {}
        self.discovery_lock = threading.Lock()
        self.probe_lock = threading.Lock()
        self.pending = None
        self.last_rows = []
        self.last_probe = 0
        self.usb_lock = threading.Lock()
        self.usb_observations = {}

    def observe_usb(self, rows):
        attached = {row['serial'] for row in rows if row.get('state') == 'device'
                    and row.get('transport') == 'usb' and row.get('serial')}
        if attached and not wireless_python().is_file():
            attached.clear()
        with self.usb_lock:
            for serial in self.usb_observations.keys() - attached:
                del self.usb_observations[serial]
            for serial in attached - self.usb_observations.keys():
                future = self.usb_observations[serial] = Future()
                threading.Thread(target=self._observe_attachment, args=(serial, future),
                                 daemon=True, name='ios-usb-wireless-address').start()

    def _observe_attachment(self, serial, future):
        try:
            endpoint = discover_routes(serial).get(serial)
            with self.usb_lock:
                if endpoint and self.usb_observations.get(serial) is future:
                    remember_endpoint(serial, endpoint)
            future.set_result(endpoint)
        except Exception as exc:
            future.set_exception(exc)

    def _refresh_routes(self):
        from perfcollectios.transport import TransportError
        try:
            self.discovered = discover_routes()
        except (OSError, ValueError, TransportError):
            self.discovered = {}
        finally:
            self.discovery_lock.release()

    def start_probe(self):
        with self.probe_lock:
            if self.pending is not None and not self.pending.done():
                return self.pending
            future = self.pending = Future()

        def probe():
            try:
                rows = self._devices() if wireless_python().is_file() else []
                self.last_rows, self.last_probe = rows, time.monotonic()
                future.set_result(rows)
            except Exception as exc:
                future.set_exception(exc)
        threading.Thread(target=probe, daemon=True, name='ios-wireless-probe').start()
        return future

    def recent_rows(self):
        return list(self.last_rows) if time.monotonic() - self.last_probe <= 6 else []

    def _devices(self):
        from perfcollect.adapters.ios.ios_backend import _market_name
        from perfcollectios.transport import TransportError
        rows = []
        known = known_endpoints()
        if time.monotonic() >= self.next_discovery and self.discovery_lock.acquire(blocking=False):
            self.next_discovery = time.monotonic() + 45
            if known or self.discovered:
                threading.Thread(target=self._refresh_routes, daemon=True, name='ios-wireless-discovery').start()
            else:
                self._refresh_routes()
        # A stale Bonjour result must not shadow an address just refreshed over USB.
        found = set()
        attempted = set()
        for serial, endpoint in (*known.items(), *self.discovered.items()):
            if serial in found or not isinstance(endpoint, dict):
                continue
            try:
                key = (serial, endpoint['host'], endpoint['port'])
                if key in attempted:
                    continue
                attempted.add(key)
                with socket.create_connection(key[1:], timeout=0.6):
                    pass
                verified_at, device = self.checked.get(key, (0, None))
                if device is None or time.monotonic() - verified_at > 30:
                    device = verified_device(serial, endpoint)
                    if device:
                        self.checked[key] = (time.monotonic(), device)
                    else:
                        self.checked.pop(key, None)
                if device and device.get('device_id') == serial:
                    remember_endpoint(serial, endpoint)
                    found.add(serial)
                    rows.append(dict(serial=self.prefix + serial, identity=serial, state='device',
                                     transport='wifi', model=device.get('model'), os_version=device.get('os_version'),
                                     market_name=_market_name(device.get('model'))))
            except (OSError, TypeError, ValueError, KeyError, TransportError):
                for cached_key in tuple(self.checked):
                    if cached_key[0] == serial:
                        self.checked.pop(cached_key, None)
        return rows

    def setup(self, serial, identity):
        if identity and serial != identity:
            raise ValueError('iPhone 设备身份已变化，请重新选择。')
        if not wireless_python().is_file():
            # The USB runtime is already available at this step. Check only
            # lockdown identity before asking for the much larger wireless SDK.
            use_backend_source(platform_root('ios'), 'perfcollectios')
            from perfcollectios.pmd_transport import BoundedWorkerRunner
            from perfcollectios.transport import TransportError
            runner = BoundedWorkerRunner(command=(os.environ.get('PERFCOLLECT_IOS_PYTHON') or sys.executable,
                                                   '-m', 'perfcollectios.pmd_worker'), connection_type='USB')
            try:
                reply = runner.run('trust_status', serial, None, threading.Event(), 8)
                device = reply['data']['device']
            except (OSError, TransportError):
                device = {}
            version = device.get('os_version')
            if device.get('device_id') == serial and isinstance(version, str) and version.split('.')[0] == '15':
                raise ValueError(f'当前无线配对流程暂不支持 iOS/iPadOS {version}。')
            raise ValueError('请先按使用教程运行 prepare-ios-wireless.ps1 准备 iOS 无线环境。')
        cached = known_endpoints().get(serial)
        endpoint = cached if cached and verified_device(serial, cached) else None
        if endpoint is None:
            with self.usb_lock:
                observation = self.usb_observations.get(serial)
            if observation:
                try:
                    observed = observation.result()
                except (OSError, ValueError, RuntimeError):
                    observed = None
                if observed and observed != cached and verified_device(serial, observed):
                    endpoint = observed
        if not endpoint:
            endpoint = discover_routes(serial, pair=True).get(serial)
        if not endpoint:
            raise ValueError('未发现这台已配对 iPhone 的无线开发服务，请保持解锁并检查 Wi-Fi。')
        backend = remote_backend(serial, endpoint)
        backend.prepare(serial)
        try:
            remember_endpoint(serial, endpoint)
        except BaseException:
            backend.close_warmup()
            raise
        return serial, backend

    def prepare(self, key, identity):
        serial = key[len(self.prefix):]
        endpoint = known_endpoints().get(serial)
        if not endpoint or identity and identity != serial:
            raise ValueError('iPhone 无线连接已变化，请重新选择设备。')
        backend = remote_backend(serial, endpoint)
        backend.prepare(serial)
        return serial, backend
