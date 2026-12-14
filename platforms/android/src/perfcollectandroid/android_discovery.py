"""Android discovery, device identity and USB-to-Wi-Fi preparation boundary."""
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import re
import threading
import time
from platforms.android.connection.adb import AdbError
from platforms.android.connection.wireless import WirelessAdb


IDENTITY_TTL_SECONDS = 15
DISCOVERY_WORKERS = 4


def _read_identity(manager, serial):
    value = manager._run(["-s", serial, "shell", "getprop", "ro.serialno"]).strip()
    return "" if value.lower() in ("", "unknown", "null", "none", "0") else value


def _fresh_identity(cached):
    return cached is not None and time.monotonic() - cached[0] <= IDENTITY_TTL_SECONDS


def _inspect_endpoint(manager, device, cached):
    if device["transport"] == "unknown":
        try:
            device["transport"] = manager.identify_transport(device)
        except (AdbError, OSError):
            return cached
    if device["transport"] in ("usb", "wifi"):
        if not _fresh_identity(cached):
            try:
                identity = _read_identity(manager, device["serial"])
            except (AdbError, OSError):
                identity = ""
            cached = (time.monotonic(), identity)
        device["identity"] = cached[1]
    return cached


def wifi_address(output):
    """Only select Wi-Fi interfaces; never use a cellular/VPN default route."""
    addresses = []
    for line in output.splitlines():
        match = re.search(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
        if match and re.fullmatch(r"(?:wlan|wifi)\d+", match[1]):
            address = ipaddress.IPv4Address(match[2])
            if not address.is_loopback and not address.is_link_local and not address.is_unspecified:
                addresses.append(str(address))
    addresses = list(dict.fromkeys(addresses))
    if len(addresses) != 1:
        raise AdbError("无法确定手机的Wi-Fi地址，请确认手机已连接Wi-Fi；仍可使用USB采集。")
    return addresses[0]


def prepare_device(manager, serial, wireless=False, expected_identity=None):
    devices = manager.devices()
    device = next((d for d in devices if d["serial"] == serial and d["state"] == "device"), None)
    if not device:
        raise AdbError("所选手机已离线，请重新连接；若手机提示USB调试授权，请点允许。")
    identity = None
    if expected_identity:
        identity = _read_identity(manager, serial)
        if identity != expected_identity:
            raise AdbError("设备身份已变化，请刷新设备列表后重新选择。")
    if not wireless:
        manager._run(["-s", serial, "shell", "echo", "perfcollect-ready"])
        return serial
    kind = manager.identify_transport(device) if device["transport"] == "unknown" else device["transport"]
    if kind != "usb":
        raise AdbError("一键转无线需要先通过USB连接并授权手机。已在线的无线设备可直接选择采集。")
    if identity is None:
        identity = _read_identity(manager, serial)
    if not identity:
        raise AdbError("无法核对手机身份，本次不切换无线；请使用USB采集。")
    address = wifi_address(manager._run(["-s", serial, "shell", "ip", "-o", "-4", "addr", "show", "scope", "global"]))
    endpoint = address + ":5555"
    manager._run(["-s", serial, "tcpip", "5555"])
    # adbd restarts after tcpip. Retry only the selected endpoint, with a finite budget.
    error = None
    for attempt in range(3):
        try:
            manager.connect(endpoint)
            actual = _read_identity(manager, endpoint)
            if actual != identity:
                raise AdbError("无线端设备身份不一致，已拒绝使用；请保留USB线并检查网络。")
            manager._run(["-s", endpoint, "shell", "echo", "perfcollect-ready"])
            return endpoint
        except AdbError as exc:
            error = exc
            if "身份不一致" in str(exc):
                break
            if attempt < 2:
                time.sleep(1)
    raise AdbError("无线连接未通过验证，请保留USB线，确认电脑与手机在可互通的同一局域网。详情：" + str(error))


class AndroidDiscovery:
    def __init__(self, manager_factory=None):
        self.manager_factory = manager_factory or WirelessAdb
        self.identities = {}
        self._scan_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache_generation = 0

    def reset_cache(self):
        with self._cache_lock:
            self._cache_generation += 1
            self.identities.clear()

    def devices(self):
        with self._scan_lock:
            with self._cache_lock:
                generation = self._cache_generation
                previous = self.identities.copy()
            manager = self.manager_factory()
            devices = [dict(device) for device in manager.devices()]
            online = [device for device in devices if device["state"] == "device"]
            identities = {}
            pending = []
            for device in online:
                serial = device["serial"]
                cached = previous.get(serial)
                if cached is not None:
                    identities[serial] = cached
                transport = device["transport"]
                if transport == "unknown" or (transport in ("usb", "wifi") and not _fresh_identity(cached)):
                    pending.append(device)
                elif transport in ("usb", "wifi"):
                    device["identity"] = cached[1]

            def inspect(device):
                return _inspect_endpoint(manager, device, previous.get(device["serial"]))

            if len(pending) <= 1:
                results = list(map(inspect, pending))
            else:
                with ThreadPoolExecutor(max_workers=min(DISCOVERY_WORKERS, len(pending))) as pool:
                    results = list(pool.map(inspect, pending))
            for device, cached in zip(pending, results):
                if cached is not None:
                    identities[device["serial"]] = cached
            with self._cache_lock:
                # A platform switch may reset the cache while ADB is still running.
                if generation == self._cache_generation:
                    self.identities = identities
            return devices

    def prepare(self, serial, wireless=False, expected_identity=None):
        return prepare_device(self.manager_factory(), serial, wireless, expected_identity)
