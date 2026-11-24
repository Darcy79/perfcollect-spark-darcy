"""Desktop routing for previously paired iPhones with a known service address."""
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time

from platform_paths import platform_root, use_backend_source


def wireless_python():
    return Path(os.environ.get('PERFCOLLECT_IOS_WIRELESS_PYTHON') or
                platform_root('ios') / '.venv-ios-wireless/Scripts/python.exe')


def endpoint_file():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'PerfCollect/ios-wireless-endpoints.json'


def known_endpoints():
    try:
        data = json.loads(endpoint_file().read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember_endpoint(serial, endpoint):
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


def discover_routes(serial=None):
    use_backend_source(platform_root('ios'), 'perfcollectios')
    from perfcollectios.pmd_transport import BoundedWorkerRunner
    runner = BoundedWorkerRunner(command=(str(wireless_python()), '-m', 'perfcollectios.pmd_worker'),
                                 connection_type='USB' if serial else 'RemotePairing')
    reply = runner.run('observe_remote_pairing_usb' if serial else 'discover_remote_pairing',
                       serial, None, threading.Event(), 38 if serial else 12)
    return {r['udid']: {'host': r['host'], 'port': r['port']} for r in reply['data']['endpoints']}


def remote_backend(serial, endpoint):
    use_backend_source(platform_root('ios'), 'perfcollectios')
    from perfcollectios import IOSAdapter
    from perfcollectios.pmd_transport import BoundedWorkerRunner, PymobiledeviceTransport
    from perfcollectios.remote_pairing import validate_endpoint
    from ios_continuous_backend import IOSContinuousBackend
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

    def _refresh_routes(self):
        from perfcollectios.transport import TransportError
        try:
            self.discovered = discover_routes()
        except (OSError, ValueError, TransportError):
            self.discovered = {}
        finally:
            self.discovery_lock.release()

    def start_probe(self):
        from concurrent.futures import Future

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
        from ios_backend import _market_name
        from perfcollectios.transport import TransportError
        rows = []
        known = known_endpoints()
        if time.monotonic() >= self.next_discovery and self.discovery_lock.acquire(blocking=False):
            self.next_discovery = time.monotonic() + 45
            if known or self.discovered:
                threading.Thread(target=self._refresh_routes, daemon=True, name='ios-wireless-discovery').start()
            else:
                self._refresh_routes()
        candidates = {**known, **self.discovered}
        for serial, endpoint in candidates.items():
            if not isinstance(endpoint, dict):
                continue
            try:
                key = (serial, endpoint['host'], endpoint['port'])
                with socket.create_connection(key[1:], timeout=0.6):
                    pass
                verified_at, device = self.checked.get(key, (0, None))
                if device is None or time.monotonic() - verified_at > 30:
                    backend = remote_backend(serial, endpoint)
                    result = backend.adapter.transport.revalidate_connection(serial, threading.Event(), 12)
                    device = result.get('device') if result.get('ok') and result.get('paired') else None
                    if device and device.get('device_id') == serial:
                        self.checked[key] = (time.monotonic(), device)
                    else:
                        self.checked.pop(key, None)
                if device and device.get('device_id') == serial:
                    remember_endpoint(serial, endpoint)
                    rows.append(dict(serial=self.prefix + serial, identity=serial, state='device',
                                     transport='wifi', model=device.get('model'),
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
            raise ValueError('尚未安装 iOS 无线采集运行环境。')
        endpoint = discover_routes(serial).get(serial)
        if not endpoint:
            raise ValueError('未发现这台已配对 iPhone 的无线开发服务，请保持解锁并检查 Wi-Fi。')
        backend = remote_backend(serial, endpoint)
        backend.prepare(serial)
        remember_endpoint(serial, endpoint)
        return serial, backend

    def prepare(self, key, identity):
        serial = key[len(self.prefix):]
        endpoint = known_endpoints().get(serial)
        if not endpoint or identity and identity != serial:
            raise ValueError('iPhone 无线连接已变化，请重新选择设备。')
        backend = remote_backend(serial, endpoint)
        backend.prepare(serial)
        return serial, backend
