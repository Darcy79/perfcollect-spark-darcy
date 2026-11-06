"""Saved complete Sysmontap packets plus synthetic Graphics, one owned fake route."""
import asyncio
import copy
import datetime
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

MODE=sys.argv[1] if len(sys.argv)>1 else "normal"
PACKETS,ATTRS,SYS_ATTRS,_=saved_packets(ROOT.parents[1]/'collector/output/ios/20261023_145107')
loop=asyncio.new_event_loop()
original_run=asyncio.run
if MODE=="network30_uncancellable_cleanup":
    # Exercise production Runner's final cancellation settlement. Directly
    # closing a fixture loop would silently destroy the stubborn task instead.
    asyncio.run=lambda coro:original_run(coro,loop_factory=lambda:loop)
else: asyncio.run=lambda coro:loop.run_until_complete(coro)
def audit(event,args):
    if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.sendmsg","socket.getaddrinfo","subprocess.Popen","os.system"}:
        raise AssertionError("Offline combined worker forbids "+event)
sys.addaudithook(audit)
if MODE in ("graphics_regress","graphics_delayed_clock"):
    from perfcollectios import combined_stream
    Original=combined_stream.GraphicsSource
    class Regression(Original):
        def __init__(self,*a,**kw):
            super().__init__(*a,**kw); self.origin=time.monotonic_ns()
        def _now(self):
            return time.monotonic_ns()-1000000000 if MODE=="graphics_delayed_clock" else self.origin-self._raw_events*1000000
    combined_stream.GraphicsSource=Regression
if MODE=="network_regress":
    from perfcollectios import network_combined
    BaseNetwork=network_combined.NetworkSource
    class NetworkRegression(BaseNetwork):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs); self.origin=time.monotonic_ns()
        def _now(self): return self.origin-self._raw_events*1000000
    network_combined.NetworkSource=NetworkRegression

class Channel:
    def __init__(self,service): self.seq=-1; self._service=service
    async def receive_plist(self):
        if self.seq==-1: self.seq=0; return {"k":0,"tv":65536}
        if MODE=="sysmon_close" and self.seq>=3: raise EOFError("synthetic sysmon close")
        await asyncio.sleep(1 if MODE in ("paced","network_paced") else (.2 if MODE=="enter_hang" else .04))
        packet=copy.deepcopy(PACKETS[self.seq%3]); self.seq+=1
        if MODE=="network30_unknown_instance":
            for row in packet:
                values=row.get("Processes",{}).get(1189)
                if values is not None:
                    for field in ("uniqueID","startAbsTime"):
                        if field in ATTRS: values[ATTRS.index(field)]=None
        if MODE=="target_dead" and self.seq==4:
            for row in packet:
                if "Processes" in row:
                    row["Processes"].pop(1189,None); row["Processes"].pop("1189",None)
                    row.update(Type=5,DeadProcesses=[1189])
        return packet
install_packet_hook(SimpleNamespace(TapMessageChannel=Channel))

class SDK(FakeRsdSDK):
    bind_native_packets=PmdDvtSDK.bind_native_packets
    iter_native_rows=PmdDvtSDK.iter_native_rows
    source_version="saved-full-sysmon-and-synthetic-graphics/offline"
    def __init__(self): super().__init__(debuggable=False,pids=[1189],fail="dvt_connect" if MODE=="network30_before_first" else None)
    def dvt(self,provider):
        parent=super().dvt(provider); self.one_parent=parent; return parent
    def network_factory(self,parent,pids,interval_ms):
        owner=self
        assert parent is owner.one_parent and pids==[1189] and interval_ms==1000
        owner.calls.append("network_create")
        def record(pid,rx,tx):
            return {"pid":pid,"net.rx.bytes":rx,"net.tx.bytes":tx,"net.bytes":rx+tx,
                "net.rx.bytes.delta":3,"time":datetime.datetime(2026,10,28,tzinfo=datetime.timezone(datetime.timedelta(hours=8)))}
        class Network:
            warmup_sample={1189:record(1189,9000,8000),77:record(77,99,88)}
            async def __aenter__(self):
                owner.calls.append("network_enter")
                if MODE=="network_enter_hang": await asyncio.Event().wait()
                return self
            async def __aexit__(self,*args):
                owner.calls.append("network_exit")
                if MODE=="network30_cleanup_hang": await asyncio.Event().wait()
                if MODE=="network30_uncancellable_cleanup":
                    while True:
                        try: await asyncio.Event().wait()
                        except asyncio.CancelledError: pass
                if MODE in ("network_cleanup_fail","network_primary_cleanup_fail"): raise RuntimeError("synthetic network stop failure")
            async def __aiter__(self):
                index=0
                while True:
                    if MODE=="network_hang": await asyncio.Event().wait()
                    if MODE=="network_close" and index>=3: return
                    if MODE in ("network_primary_cleanup_fail","network30_uncancellable_cleanup") and index>=3:
                        from perfcollectios.transport import TransportError
                        raise TransportError("permission_denied","Synthetic network source denied next sample")
                    await asyncio.sleep(1.13 if MODE=="network_paced" else (.7 if MODE=="network_slow" else .13))
                    rx=0 if index==0 else 100 if index==1 else 5 if index==2 else 100*index
                    target=record(1189,rx,rx*2)
                    response={1189:target,77:record(77,777,888)}
                    if MODE=="network_missing": response={77:record(77,777,888)}
                    if MODE=="network_conflict": target["pid"]=77
                    if MODE=="network_rebind" and index==2: owner.pids=[9999]
                    index+=1
                    yield response
        return Network()
    def device_info(self,dvt):
        base=super().device_info(dvt)
        async def schema(): return ATTRS
        base.sysmon_process_attributes=schema
        return base
    async def standard_sysmon(self,dvt,interval_ms):
        return self.sysmon(dvt,process_attributes=ATTRS,system_attributes=SYS_ATTRS,interval_ms=interval_ms)
    def sysmon(self,*a,**kw):
        base=super().sysmon(*a,**kw); owner=self
        class Tap:
            _config=base._config
            async def _service_ref(self): return await base._service_ref()
            async def __aenter__(self):
                await base.__aenter__(); self.channel=Channel(await self._service_ref())
                await self.channel.receive_plist(); return self
        return Tap()
    def graphics_factory(self,parent):
        owner=self; owner.calls.append("graphics_create")
        class Graphics:
            async def __aenter__(self):
                owner.calls.append("graphics_enter")
                if MODE=="enter_hang": await asyncio.Event().wait()
                return self
            async def __aexit__(self,*args):
                owner.calls.append("graphics_exit")
                if MODE=="cleanup_fail": raise RuntimeError("synthetic Graphics cleanup failure")
            async def __aiter__(self):
                index=0
                while True:
                    if MODE=="graphics_hang": await asyncio.Event().wait()
                    if MODE=="graphics_close" and index>=3: return
                    await asyncio.sleep(1.07 if MODE in ("paced","network_paced") else (.8 if MODE=="slow_graphics" else .09))
                    index+=1
                    yield {"CoreAnimationFramesPerSecond":0 if index==2 else 60,
                        "Device Utilization %":28,"Renderer Utilization %":28,"Tiler Utilization %":5}
            async def fps(self): raise AssertionError("A second consumer is forbidden")
        return Graphics()

if MODE=="network30_bytes":
    from perfcollectios import network_combined
    OriginalSession=network_combined.NetworkCombinedSession
    class TinyQuota(OriginalSession):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs)
            self.spool.source_limits["network_raw"]=5000
    network_combined.NetworkCombinedSession=TinyQuota

try: code=main(sdk_factory=SDK)
finally: loop.close()
raise SystemExit(code)
