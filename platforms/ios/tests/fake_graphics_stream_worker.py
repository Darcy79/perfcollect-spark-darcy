"""Synthetic Graphics events via real owned-route/stream machinery; no devices."""
import asyncio
import sys
import time
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios.stream_worker import main

MODE=sys.argv[1] if len(sys.argv)>1 else "normal"
if MODE=="host_regress":
    from perfcollectios import graphics_stream
    OriginalSource=graphics_stream.GraphicsSource
    class RegressingSource(OriginalSource):
        def _now(self):
            return self.test_origin-self._raw_events*1000000
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs)
            self.test_origin=time.monotonic_ns()
    graphics_stream.GraphicsSource=RegressingSource
class SDK(FakeRsdSDK):
    def __init__(self): super().__init__(debuggable=False)
    def graphics_factory(self,parent):
        owner=self; owner.calls.append("graphics_create")
        class Graphics:
            async def __aenter__(self):
                owner.calls.append("graphics_enter")
                if MODE=="enter_hang": await asyncio.Event().wait()
                return self
            async def __aexit__(self,*args):
                owner.calls.append("graphics_exit")
                if MODE=="exit_error": raise RuntimeError("synthetic graphics stop failed")
            async def __aiter__(self):
                index=0
                while True:
                    if MODE=="hang" and index>=1: await asyncio.Event().wait()
                    if MODE=="close" and index>=2: return
                    await asyncio.sleep(1 if MODE=="paced" else .04)
                    index+=1
                    if MODE=="regress":
                        # Native timestamps are raw and have no reviewed clock.
                        yield {"CoreAnimationFramesPerSecond":60,"timestamp":100-index}
                    elif MODE=="dispatch": yield ("sample:",[{"CoreAnimationFramesPerSecond":60,"Device Utilization %":23}])
                    else: yield {"CoreAnimationFramesPerSecond":0 if index==2 else 60,"Device Utilization %":23,
                        "Renderer Utilization %":7,"Tiler Utilization %":None,"timestamp":1234+index}
            async def fps(self): raise AssertionError("Second consumer forbidden")
        return Graphics()
raise SystemExit(main(sdk_factory=SDK))
