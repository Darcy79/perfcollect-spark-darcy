"""Full saved packets, repeated offline; real stream worker, no device SDK init."""
import asyncio
import copy
from pathlib import Path
import sys
import time
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"tools"))
from measure_stream_host import saved_packets
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios.dvt_api import PmdDvtSDK
from perfcollectios.native_packets import install_packet_hook
from perfcollectios.stream_worker import main

MODE=sys.argv[1] if len(sys.argv)>1 else "fast"
BUNDLE=ROOT.parents[1]/'collector/output/ios/20261023_145107'
PACKETS,ATTRS,SYS_ATTRS,_=saved_packets(BUNDLE)
# Initialize only the Windows host wakeup loop before prohibiting socket IO.
loop=asyncio.new_event_loop()
asyncio.run=lambda coro:loop.run_until_complete(coro)
def audit(event,args):
    if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.sendmsg","socket.getaddrinfo","subprocess.Popen","os.system"}:
        raise AssertionError("Offline long replay forbids "+event)
sys.addaudithook(audit)

class Channel:
    def __init__(self,service): self._service=service; self.seq=-1; self.heart=0; self.origin=None
    async def receive_plist(self):
        if self.seq==-1: self.seq=0; return {"k":0,"tv":65536}
        if MODE=="source_close" and self.seq>=12: raise EOFError("Offline source closed after 12 target observations")
        if self.origin is None: self.origin=time.monotonic()
        if MODE=="paced": await asyncio.sleep(max(0,self.origin+self.seq-time.monotonic()))
        if MODE=="heartbeat" and self.heart<8:
            self.heart+=1
            return {"k":8,"heart":self.seq*8+self.heart}
        self.heart=0
        packet=copy.deepcopy(PACKETS[self.seq%3]); self.seq+=1
        return packet
install_packet_hook(SimpleNamespace(TapMessageChannel=Channel))

class SDK(FakeRsdSDK):
    bind_native_packets=PmdDvtSDK.bind_native_packets
    iter_native_rows=PmdDvtSDK.iter_native_rows
    source_version="saved-full-packets/repeated-offline-replay"
    def __init__(self):
        super().__init__(debuggable=False,pids=[1189]*13+[0] if MODE=="target_exit" else [1189])
    def device_info(self,dvt):
        base=super().device_info(dvt)
        async def schema(): return ATTRS
        base.sysmon_process_attributes=schema
        return base
    async def standard_sysmon(self,dvt,interval_ms):
        return self.sysmon(dvt,process_attributes=ATTRS,system_attributes=SYS_ATTRS,interval_ms=interval_ms)
    def sysmon(self,*a,**kw):
        base=super().sysmon(*a,**kw)
        class Tap:
            _config=base._config
            async def _service_ref(self): return await base._service_ref()
            async def __aenter__(self):
                await base.__aenter__(); self.channel=Channel(await self._service_ref())
                await self.channel.receive_plist(); return self
        return Tap()
try: code=main(sdk_factory=SDK)
finally: loop.close()
raise SystemExit(code)
