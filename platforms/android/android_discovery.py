"""Android discovery, device identity and USB-to-Wi-Fi preparation boundary."""
import ipaddress
import re
import time
from adb import AdbError
from wireless import WirelessAdb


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
    if expected_identity:
        actual = manager._run(["-s", serial, "shell", "getprop", "ro.serialno"]).strip()
        if actual != expected_identity:
            raise AdbError("设备身份已变化，请刷新设备列表后重新选择。")
    if not wireless:
        manager._run(["-s", serial, "shell", "echo", "perfcollect-ready"])
        return serial
    kind = manager.identify_transport(device) if device["transport"] == "unknown" else device["transport"]
    if kind != "usb":
        raise AdbError("一键转无线需要先通过USB连接并授权手机。已在线的无线设备可直接选择采集。")
    identity = manager._run(["-s", serial, "shell", "getprop", "ro.serialno"]).strip()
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
            actual = manager._run(["-s", endpoint, "shell", "getprop", "ro.serialno"]).strip()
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

    def reset_cache(self):
        self.identities.clear()

    def devices(self):
        manager = self.manager_factory()
        devices = manager.devices()
        for device in devices:
            if device["state"] == "device" and device["transport"] == "unknown":
                device["transport"] = manager.identify_transport(device)
            if device["state"] == "device" and device["transport"] in ("usb", "wifi"):
                cached = self.identities.get(device["serial"])
                if not cached or time.monotonic() - cached[0] > 15:
                    try:
                        identity = manager._run(["-s", device["serial"], "shell", "getprop", "ro.serialno"]).strip()
                        if not identity or identity.lower() in ("unknown", "null", "none", "0"):
                            identity = ""
                    except (AdbError, OSError):
                        identity = ""
                    cached = (time.monotonic(), identity)
                    self.identities[device["serial"]] = cached
                device["identity"] = cached[1]
        online_serials = {d["serial"] for d in devices if d["state"] == "device"}
        self.identities = {k: v for k, v in self.identities.items() if k in online_serials}
        return devices

    def prepare(self, serial, wireless=False, expected_identity=None):
        return prepare_device(self.manager_factory(), serial, wireless, expected_identity)
