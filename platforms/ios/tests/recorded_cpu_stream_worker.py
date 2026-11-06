"""Synthetic target rows over the real worker protocol; no SDK or device access."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios.dvt_api import PmdDvtSDK
from perfcollectios.native_packets import install_packet_hook
from perfcollectios.stream_worker import main

FIXTURE=json.loads((Path(__file__).resolve().parents[1]/"fixtures/synthetic/process_fields.json").read_text(encoding="utf-8"))
MODE=sys.argv[1] if len(sys.argv)>1 else "normal"
ATTRS=list(FIXTURE["process_attributes"])
if MODE=="missing_schema": ATTRS.remove("cpuUsage")
if MODE=="missing_extra_schema":
    ATTRS=[a for a in ATTRS if a not in ("memResidentSize","diskBytesRead")]

class Channel:
    def __init__(self,service,attrs): self._service=service; self.attrs=attrs; self.index=-1
    async def receive_plist(self):
        self.index+=1
        if self.index==0: return {"k":0,"tv":65536}
        await asyncio.sleep(.03)
        source=FIXTURE["rows"][self.index-1]
        row=dict(zip(FIXTURE["process_attributes"],source["values"]))
        if MODE=="first_memory_null" and self.index==1: row["physFootprint"]=None
        if MODE=="extra_null": row.update(memResidentSize=None,diskBytesRead=None)
        if MODE=="extra_invalid": row.update(memResidentSize=-1,memVirtualSize=True,memCompressed=1.5,memAnon="unknown",memRPrvt=float("nan"),diskBytesRead=[1,2])
        if MODE=="io_decrease": row["diskBytesRead"]=1000//self.index
        if self.index>1:
            variants={"over100":175.25,"later_null":None,"negative":-1,"nan":float("nan"),"bool":True,
                "string":"unknown","container":[1,2,3]}
            if MODE in variants: row["cpuUsage"]=variants[MODE]
        return {"Processes":{FIXTURE["pid"]:[row[a] for a in self.attrs]},
            "Type":source["Type"],"StartMachAbsTime":source["StartMachAbsTime"],"EndMachAbsTime":source["EndMachAbsTime"],
            "fixture_provenance":"synthetic process observation"}

install_packet_hook(SimpleNamespace(TapMessageChannel=Channel))

class SDK(FakeRsdSDK):
    bind_native_packets=PmdDvtSDK.bind_native_packets
    iter_native_rows=PmdDvtSDK.iter_native_rows
    source_version="synthetic/pymobiledevice3-11.32.0-offline-replay"
    def __init__(self): super().__init__(debuggable=False,pids=[FIXTURE["pid"]])
    def device_info(self,dvt):
        base=super().device_info(dvt)
        async def schema(): return ATTRS
        base.sysmon_process_attributes=schema
        return base
    def sysmon(self,*args,**kwargs):
        base=super().sysmon(*args,**kwargs)
        class Tap:
            _config=base._config
            async def _service_ref(self): return await base._service_ref()
            async def __aenter__(self):
                await base.__aenter__()
                self.channel=Channel(await self._service_ref(),kwargs["process_attributes"])
                await self.channel.receive_plist()
                return self
        return Tap()

raise SystemExit(main(sdk_factory=SDK))
