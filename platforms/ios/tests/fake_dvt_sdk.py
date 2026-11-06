"""Synthetic implementation of reviewed SDK call signatures; no real SDK imports."""
import asyncio
from types import SimpleNamespace
from perfcollectios.dtx_budget import BudgetState

SERIAL = "SYNTHETIC-DVT"
APP = "invalid.synthetic.dvt"


class FakeDvtSDK:
    execution = "synthetic"
    source_version = "fake-dvt/synthetic-v1"
    def __init__(self, *, version="16.7.10", paired=True, mode=True, debuggable=True,
                 fail=None, pids=None, rows=None, hang=False):
        self.calls = []
        self.budget = BudgetState()
        self.mode, self.debuggable, self.fail, self.hang = mode, debuggable, fail, hang
        self.pids = list(pids or [42])
        self.rows = rows
        self.client = SimpleNamespace(udid=SERIAL, paired=paired, service=SimpleNamespace(mux_device=SimpleNamespace(connection_type="USB")),
                                      all_values={"DeviceClass": "iPhone", "ProductVersion": version, "ProductType": "iPhone-synthetic", "BuildVersion": "synthetic-build"})
        async def mode_status():
            self.calls.append("developer_mode_read")
            return self.mode
        async def close():
            self.calls.append("lockdown_close")
            if self.fail == "lockdown_close": raise RuntimeError("synthetic cleanup failure")
        self.client.get_developer_mode_status, self.client.close = mode_status, close

    async def connect(self, **kwargs):
        self.calls.append(("lockdown_connect", kwargs))
        return self.client

    def dvt(self, client):
        owner = self
        class Dvt:
            async def connect(self):
                owner.calls.append("dvt_connect")
                if owner.fail == "dvt_connect": raise RuntimeError("synthetic service failure")
            async def close(self): owner.calls.append("dvt_close")
        return Dvt()

    def device_info(self, dvt):
        owner = self
        class Info:
            async def connect(self): owner.calls.append("info_connect")
            async def sysmon_process_attributes(self):
                owner.calls.append("schema")
                return ["pid", "uniqueID"] if owner.fail == "schema" else ["pid", "physFootprint", "uniqueID"]
            async def close(self): owner.calls.append("info_close")
        return Info()

    def process_control(self, dvt):
        owner = self
        class Control:
            async def connect(self): owner.calls.append("control_connect")
            async def process_identifier_for_bundle_identifier(self, bundle):
                owner.calls.append(("bundle_to_pid", bundle))
                return owner.pids.pop(0) if len(owner.pids) > 1 else owner.pids[0]
            async def is_debuggable(self, pid):
                owner.calls.append(("debuggable", pid))
                return owner.debuggable
            async def close(self): owner.calls.append("control_close")
        return Control()

    def sysmon(self, dvt, *, process_attributes, system_attributes, interval_ms):
        owner = self
        owner.calls.append(("sysmon_config", process_attributes, system_attributes, interval_ms))
        class Service:
            async def stop(self):
                owner.calls.append("tap_stop")
                if owner.fail=="budget_on_stop": owner.budget.reject("synthetic budget fault during stop")
                if owner.fail in ("tap_stop", "queue_closed_stop", "sample_error_stop"):
                    raise RuntimeError("synthetic stop failure")
        service = Service()
        class Tap:
            _config = {"ur":1, "bm":0, "procAttrs":process_attributes, "sysAttrs":system_attributes,
                       "cpuUsage":True, "physFootprint":True, "sampleInterval":interval_ms*1_000_000}
            async def _service_ref(self):
                owner.calls.append("tap_acquire")
                return service
            async def __aenter__(self):
                owner.calls.append("tap_start")
                if owner.fail == "tap_permission": raise PermissionError("synthetic remote sysmon denial")
                if getattr(owner, "start_marker", None):
                    from pathlib import Path
                    Path(owner.start_marker).write_text("synthetic tap started", encoding="ascii")
                if owner.fail == "tap_start": raise RuntimeError("synthetic lost ack after start")
                return self
            async def __aiter__(self):
                if owner.fail == "queue_closed_stop":
                    class QueueShutDown(Exception): pass
                    owner.budget.observe("reader_exception", error={"exception_type":"IncompleteReadError"})
                    raise QueueShutDown("synthetic closed queue")
                if owner.fail == "sample_error_stop":
                    raise ValueError("synthetic primary sample error")
                if owner.hang:
                    await asyncio.Event().wait()
                rows = owner.rows
                if rows is None:
                    values = {"pid": 42, "physFootprint": 1048576, "uniqueID": "synthetic-instance"}
                    rows = [{"Processes": {42: [values[a] for a in process_attributes]}, "Timestamp": 123} for _ in range(10)]
                for row in rows:
                    owner.calls.append("native_row")
                    yield row
        return Tap()

    async def standard_sysmon(self, dvt, interval_ms):
        self.calls.append("sdk_standard_factory")
        info = self.device_info(dvt)
        await info.connect()
        try: attributes = list(await info.sysmon_process_attributes())
        finally: await info.close()
        return self.sysmon(dvt, process_attributes=attributes, system_attributes=["vmUsed","cpuCount"], interval_ms=interval_ms)


class FakeRsdSDK(FakeDvtSDK):
    """Synthetic RSD handshake/ownership; not a recorded iOS26 service response."""
    def __init__(self, *, version="26.0", rsd_fail=None, **kwargs):
        super().__init__(version=version, **kwargs)
        self.rsd_fail = rsd_fail

    def rsd_owner(self, client):
        owner = self
        class Owner:
            async def aopen(self):
                owner.calls.append("owned_rsd_open")
                if owner.rsd_fail == "open": raise RuntimeError("synthetic partial tunnel setup failure")
                props = {"UniqueDeviceID": client.udid, "OSVersion": client.all_values["ProductVersion"],
                         "BuildVersion": client.all_values["BuildVersion"], "ProductType": client.all_values["ProductType"]}
                services = {"com.apple.instruments.dtservicehub": {"Port": 12345}}
                if owner.rsd_fail == "identity": props["UniqueDeviceID"] = "WRONG-DEVICE"
                if owner.rsd_fail == "build": props["BuildVersion"] = "WRONG-BUILD"
                if owner.rsd_fail == "service": services = {}
                return SimpleNamespace(udid=client.udid, peer_info={"Properties": props, "Services": services}, is_in_process_tunnel=True)
            async def aclose(self):
                owner.calls.append("owned_rsd_close")
                if owner.rsd_fail == "close": raise RuntimeError("synthetic tunnel cleanup failure")
        return Owner()
