import threading
import time
import unittest
from unittest.mock import patch

from platforms.android.android_discovery import AndroidDiscovery, prepare_device
from platforms.android.connection.adb import AdbError


def endpoint(serial, transport="usb", state="device"):
    return {"serial": serial, "transport": transport, "state": state, "model": "Same model"}


class FakeManager:
    wifi = "192.0.2.8:5555"

    def __init__(self, devices, identities, delay=0, on_identity=None):
        self.adapter_devices = devices
        self.identities = identities
        self.delay = delay
        self.on_identity = on_identity
        self.commands = []
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def devices(self):
        self.commands.append(("devices", "-l"))
        if self.delay:
            time.sleep(self.delay)
        return self.adapter_devices

    def identify_transport(self, device):
        self._run(["-s", device["serial"], "get-devpath"])
        return "usb"

    def connect(self, address):
        self._run(["connect", address])

    def _run(self, args):
        with self.lock:
            self.commands.append(tuple(args))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if args[-1] == "ro.serialno":
                if self.on_identity:
                    self.on_identity(args[1])
                value = self.identities[args[1]]
                if isinstance(value, Exception):
                    raise value
                return value
            if "addr" in args:
                return "3: wlan0 inet 192.0.2.8/24"
            return "perfcollect-ready"
        finally:
            with self.lock:
                self.active -= 1

    def identity_commands(self):
        return [command[1] for command in self.commands if command[-1] == "ro.serialno"]


class AndroidDiscoveryLatencyTests(unittest.TestCase):
    def test_cold_endpoints_overlap_with_a_bound_and_hot_scan_keeps_original_order(self):
        serials = ["USB2", FakeManager.wifi, "USB1", "USB4", "USB3", "USB5"]
        devices = [endpoint(serial, "wifi" if serial == FakeManager.wifi else "usb")
                   for serial in serials]
        devices.insert(2, endpoint("offline", state="offline"))
        devices.append(endpoint("locked", state="unauthorized"))
        identities = {serial: "phone-" + serial for serial in serials}
        identities[FakeManager.wifi] = identities["USB2"]
        first_batch = threading.Barrier(4)
        manager = FakeManager(devices, identities,
                              on_identity=lambda serial: first_batch.wait(3) if serial in serials[:4] else None)
        discovery = AndroidDiscovery(lambda: manager)
        cold = discovery.devices()
        self.assertEqual([device["serial"] for device in cold], [device["serial"] for device in devices])
        self.assertEqual([device.get("identity") for device in cold],
                         [identities.get(device["serial"]) for device in devices])
        self.assertCountEqual(manager.identity_commands(), serials)
        self.assertEqual(manager.peak, 4)
        self.assertEqual(discovery.devices(), cold)
        self.assertEqual(len(manager.commands), 8)  # two enumerations, six identity reads

    def test_single_device_cache_expires_and_is_evicted_on_offline(self):
        manager = FakeManager([endpoint("USB")], {"USB": "phone-before"})
        discovery = AndroidDiscovery(lambda: manager)
        with patch("platforms.android.android_discovery.time.monotonic", return_value=10) as clock:
            self.assertEqual(discovery.devices()[0]["identity"], "phone-before")
            manager.identities["USB"] = "phone-after"
            clock.return_value = 25
            self.assertEqual(discovery.devices()[0]["identity"], "phone-before")
            clock.return_value = 25.01
            self.assertEqual(discovery.devices()[0]["identity"], "phone-after")
            manager.adapter_devices[0]["state"] = "offline"
            self.assertNotIn("identity", discovery.devices()[0])
            manager.adapter_devices[0]["state"] = "device"
            self.assertEqual(discovery.devices()[0]["identity"], "phone-after")
        self.assertEqual(manager.identity_commands(), ["USB"] * 3)
        self.assertEqual(manager.peak, 1)

    def test_one_endpoint_failure_and_invalid_identity_do_not_hide_other_endpoints(self):
        devices = [endpoint("failed"), endpoint("invalid"), endpoint("usb", "unknown")]
        manager = FakeManager(devices, {"failed": AdbError("offline"), "invalid": "null", "usb": "ok"})
        result = AndroidDiscovery(lambda: manager).devices()
        self.assertEqual([device["identity"] for device in result], ["", "", "ok"])
        self.assertEqual(result[-1]["transport"], "usb")
        self.assertNotIn("identity", devices[-1])

    def test_platform_reset_does_not_repopulate_cache_from_an_in_flight_scan(self):
        entered, release = threading.Event(), threading.Event()

        def slow_identity(serial):
            entered.set()
            release.wait(3)

        manager = FakeManager([endpoint("USB")], {"USB": "phone"}, on_identity=slow_identity)
        discovery = AndroidDiscovery(lambda: manager)
        worker = threading.Thread(target=discovery.devices)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            discovery.reset_cache()
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(discovery.identities, {})
        self.assertEqual(discovery.devices()[0]["identity"], "phone")
        self.assertEqual(manager.identity_commands(), ["USB", "USB"])

    def test_verified_usb_identity_is_reused_only_within_this_prepare(self):
        manager = FakeManager([endpoint("USB")], {"USB": "phone", FakeManager.wifi: "phone"})
        self.assertEqual(prepare_device(manager, "USB", True, "phone"), FakeManager.wifi)
        self.assertEqual(manager.identity_commands(), ["USB", FakeManager.wifi])
        self.assertEqual(len(manager.commands), 7)
        manager.commands.clear()
        manager.identities["USB"] = "other-phone"
        with self.assertRaisesRegex(AdbError, "身份已变化"):
            prepare_device(manager, "USB", True, "phone")
        self.assertEqual(manager.identity_commands(), ["USB"])
        self.assertEqual(len(manager.commands), 2)

    def test_wireless_target_has_its_own_identity_and_invalid_source_fails_closed(self):
        manager = FakeManager([endpoint("USB")], {"USB": "phone", FakeManager.wifi: "another"})
        with self.assertRaisesRegex(AdbError, "身份不一致"):
            prepare_device(manager, "USB", True)
        self.assertEqual(manager.identity_commands(), ["USB", FakeManager.wifi])
        self.assertEqual(manager.commands.count(("connect", FakeManager.wifi)), 1)
        self.assertFalse(any(command[-1] == "perfcollect-ready" for command in manager.commands))
        manager.commands.clear()
        manager.identities["USB"] = "unknown"
        with self.assertRaisesRegex(AdbError, "无法核对"):
            prepare_device(manager, "USB", True)
        self.assertEqual(manager.identity_commands(), ["USB"])
        self.assertEqual(len(manager.commands), 2)
