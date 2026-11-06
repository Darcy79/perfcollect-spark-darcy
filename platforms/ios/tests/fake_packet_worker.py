"""Packet boundary worker fixture; no SDK imports or device calls."""
import sys
import json
from pathlib import Path
from types import SimpleNamespace
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios import dvt_api
from perfcollectios.native_packets import install_packet_hook
from perfcollectios.pmd_worker import main

mode = sys.argv[1]
ROW = {"Processes":{42:[42,1048576,"synthetic-instance"]},"System":[99,6],"Timestamp":123}

class Channel:
    def __init__(self,service,packets): self._service,self.packets=service,iter(packets)
    async def receive_plist(self): return next(self.packets)
install_packet_hook(SimpleNamespace(TapMessageChannel=Channel))

class SDK(FakeRsdSDK):
    bind_native_packets = dvt_api.PmdDvtSDK.bind_native_packets
    iter_native_rows = dvt_api.PmdDvtSDK.iter_native_rows
    def sysmon(self,*args,**kwargs):
        base=super().sysmon(*args,**kwargs)
        observed=None
        if mode=="dict": packet=ROW
        elif mode=="list": packet=[{"System":[1,2]},ROW]
        elif mode=="mixed": packet=[ROW,"unknown-item"]
        elif mode=="scalar": packet="unknown-packet"
        elif mode=="control": packet={"unknown-control":7}
        elif mode=="secret": packet={**ROW,"HostPrivateKey":"MUST-NOT-APPEAR-IN-EVIDENCE"}
        elif mode in ("observed_heartbeat","invalid_heartbeat"):
            fixture=json.loads((Path(__file__).resolve().parents[1]/"fixtures/device_observed/ios26_capture06_controls.json").read_text(encoding="utf-8"))
            observed=fixture["packets"]
            if mode=="invalid_heartbeat":
                packet={**observed[1],"unreviewed":1}
                observed=None
            else: packet=ROW
        else: raise AssertionError(mode)
        class Tap:
            _config=base._config
            async def _service_ref(self): return await base._service_ref()
            async def __aenter__(self):
                await base.__aenter__()
                service=await self._service_ref()
                self.channel=Channel(service,[*observed,packet] if observed is not None else [[],packet])
                await self.channel.receive_plist()  # same single consumed SDK-enter packet
                return self
            async def __aiter__(self):
                raise AssertionError("SDK packet must not be flattened by legacy iterator")
                yield
        return Tap()

dvt_api.PmdDvtSDK=SDK
code=main()
assert not any(k=="pymobiledevice3" or k.startswith("pymobiledevice3.") for k in sys.modules)
raise SystemExit(code)
