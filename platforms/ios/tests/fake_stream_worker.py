"""Synthetic SDK tap for the actual persistent subprocess protocol."""
import asyncio
import sys
from types import SimpleNamespace
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios.dvt_api import PmdDvtSDK
from perfcollectios.native_packets import install_packet_hook
from perfcollectios.stream_worker import main

MODE=sys.argv[1] if len(sys.argv)>1 else "normal"
class Channel:
    def __init__(self,service,attrs): self._service=service; self.attrs=attrs; self.index=-1
    async def receive_plist(self):
        self.index+=1
        if self.index==0: return {"k":0,"tv":65536}
        if MODE=="hang" and self.index>1: await asyncio.Event().wait()
        await asyncio.sleep(.03)
        value=None if MODE=="null_first" and self.index==1 else 1000+self.index
        identity="changed" if MODE=="identity" and self.index>1 else "stream-instance"
        row={"pid":42,"physFootprint":value,"uniqueID":identity}
        return {"Processes":{42:[row[a] for a in self.attrs]},"synthetic_padding":"fixture-full-packet"}
install_packet_hook(SimpleNamespace(TapMessageChannel=Channel))

class SDK(FakeRsdSDK):
    bind_native_packets=PmdDvtSDK.bind_native_packets
    iter_native_rows=PmdDvtSDK.iter_native_rows
    def __init__(self): super().__init__(debuggable=False)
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
