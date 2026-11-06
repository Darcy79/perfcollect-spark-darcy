"""Synthetic WeChat-labelled fixture, no SDK imports, devices or networking."""
import sys
from types import SimpleNamespace
from fake_dvt_sdk import FakeRsdSDK, SERIAL
from perfcollectios import dvt_api, pmd_worker

BUNDLE = "com.tencent.xin"  # fixture identity, not a queried installed WeChat
mode = sys.argv[1] if len(sys.argv) > 1 else "normal"


class WorkbenchSDK(FakeRsdSDK):
    def __init__(self):
        pid = 43 if mode == "restarted" else 42
        super().__init__(debuggable=False, fail="tap_permission" if mode == "denied" else None,
                         hang=mode == "hang", pids=[42, 43] if mode == "pid_change" else [pid],
                         rows=[{"Processes": {pid: [pid, 1048576, "fixture-instance-" + str(pid)]}, "Timestamp": 123}])
        if len(sys.argv) > 2: self.start_marker = sys.argv[2]
        if mode == "cpu":
            self.rows = [{"Processes":{42:[42,1048576,"fixture-instance-42",cpu]},"Timestamp":123+i}
                         for i,cpu in enumerate((0.0,12.5))]
        if mode == "standard":
            self.rows = [{"Processes":{42:[1048576,42,0.0,"fixture-instance-42",123,2097152]},
                          "System":[999999,6], "Timestamp":123}]
        if mode == "unpaired": self.client.paired = False
        if mode == "developer_off": self.mode = False
        if mode == "rsd_missing": self.rsd_fail = "service"

    def device_info(self, dvt):
        info = super().device_info(dvt)
        if mode == "cpu":
            original = info.sysmon_process_attributes
            async def attributes(): return [*await original(), "cpuUsage"]
            info.sysmon_process_attributes = attributes
        if mode == "standard":
            async def standard_attributes():
                return ["physFootprint","pid","cpuUsage","uniqueID","startAbsTime","residentSize"]
            info.sysmon_process_attributes = standard_attributes
        return info

    async def list_devices(self):
        return [SimpleNamespace(serial=SERIAL, connection_type="USB")]

    def proxy(self, client):
        class Proxy:
            async def connect(self): pass
            async def close(self): pass
            async def lookup(self, **kwargs):
                return {BUNDLE: {"CFBundleIdentifier": BUNDLE, "CFBundleDisplayName": "微信（合成夹具）",
                                 "CFBundleName": "SyntheticWeChat", "CFBundleVersion": "synthetic-only"}}
        return Proxy()

    def process_control(self, dvt):
        control = super().process_control(dvt)
        async def forbidden(*args, **kwargs):
            raise AssertionError("No debug/task/attach/process mutation in ordinary observation")
        control.is_debuggable = control.launch = control.kill = control.signal = forbidden
        control.suspend = control.resume = control.disable_memory_limit_for_pid = forbidden
        return control


dvt_api.PmdDvtSDK = pmd_worker.PmdSDK = WorkbenchSDK
exit_code = pmd_worker.main()
assert not any(name == "pymobiledevice3" or name.startswith("pymobiledevice3.") for name in sys.modules)
raise SystemExit(exit_code)
