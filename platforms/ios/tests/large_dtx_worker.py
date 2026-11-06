"""Actual pinned DTX fragmented decode -> production worker, synthetic target only."""
import asyncio
import json
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from fake_dvt_sdk import FakeRsdSDK
from perfcollectios.environment_check import diagnose_environment
assert diagnose_environment()["ok"]
# Windows event-loop creation uses a loopback self-pipe. Create that host-only
# runtime before the audit, like the existing in-memory SDK fixture.
loop=asyncio.new_event_loop()
asyncio.run=lambda awaitable:loop.run_until_complete(awaitable)

def audit(event,args):
    if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.sendmsg",
                 "socket.getaddrinfo","subprocess.Popen","os.system","os.posix_spawn"}:
        frames=traceback.extract_stack(limit=12)
        if not (event=="socket.bind" and len(args)>1 and args[1]==("::1",0) and
                any(f.name=="_has_ipv6" and f.filename.replace('\\','/').endswith('/urllib3/util/connection.py') for f in frames)):
            raise AssertionError("Offline large fixture forbids "+event)
        raise PermissionError("Offline IPv6 probe blocked")
sys.addaudithook(audit)
from bpylist2 import archiver
from perfcollectios import dvt_api
from perfcollectios.pmd_worker import main
from pymobiledevice3.dtx.connection import DTXConnection
from pymobiledevice3.dtx.channel import DTXChannel
from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
from pymobiledevice3.dtx.fragment import DTXFragment, DTXTransportFlags
from pymobiledevice3.services.dvt.instruments.tap import TapService, TapMessageChannel

RealSDK=dvt_api.PmdDvtSDK
real=RealSDK()
SIZE=int(sys.argv[1])
REPEATS=int(sys.argv[2]) if len(sys.argv)>2 else 1
PACED=len(sys.argv)>4 and sys.argv[4]=="paced"

def payload_for(row):
    data=archiver.archive(row)
    return b"".join(DTXMessage(DTXMessageType.DATA,payload_data=memoryview(data)).chunks())

class SDK(FakeRsdSDK):
    bind_native_packets=lambda self,service,recorder:RealSDK.bind_native_packets(self,self.actual_service,recorder)
    iter_native_rows=RealSDK.iter_native_rows
    def __init__(self):
        super().__init__(debuggable=False)
        self.budget=real.budget
        self.mutable_array_class=real.mutable_array_class
    def configure_capacity(self,profile): real.configure_capacity(profile)
    def sysmon(self,*args,**kwargs):
        base=super().sysmon(*args,**kwargs)
        class Writer:
            def get_extra_info(self,*a): return None
            def close(self): pass
            async def wait_closed(self): pass
        stream=asyncio.StreamReader()
        conn=DTXConnection(stream,Writer()); conn._handshake_done.set_result({})
        channel=DTXChannel(4,"com.apple.instruments.server.services.sysmontap",conn)
        conn._channels[4]=channel
        service=TapService(conn.ctx.child(channel=channel))
        self.actual_service=service
        row={"Processes":{42:[42,1048576,"synthetic-instance"]},
             "synthetic_declared_size":SIZE,"synthetic_padding":""}
        length=SIZE-len(payload_for(row))
        for _ in range(5):
            row["synthetic_padding"]="\\"*length
            payload=payload_for(row)
            if len(payload)==SIZE: break
            length+=SIZE-len(payload)
        assert len(payload)==SIZE
        bodies=[payload[i:i+65536] for i in range(0,len(payload),65536)]
        count=len(bodies)+1
        first=DTXFragment(index=0,count=count,data_size=SIZE,identifier=13,
            conversation_index=0,channel_code=-4,flags=DTXTransportFlags.NONE)
        ack=payload_for({"k":0,"tv":65536})
        frames=[b"".join(DTXFragment(index=0,count=1,data_size=len(ack),identifier=1,
            conversation_index=0,channel_code=-4,flags=DTXTransportFlags.NONE,payload=memoryview(ack)).chunks())]
        for point in range(REPEATS):
            first.identifier=13+point
            frames.append(b"".join(first.chunks()))
            for i,body in enumerate(bodies,1):
                frames.append(b"".join(DTXFragment(index=i,count=count,data_size=len(body),identifier=13+point,
                    conversation_index=0,channel_code=-4,flags=DTXTransportFlags.NONE,payload=memoryview(body)).chunks()))
        owner=self
        class Tap:
            _config=base._config
            async def _service_ref(self): return await base._service_ref()
            async def __aenter__(self):
                await base.__aenter__()
                self.channel=TapMessageChannel(service)
                channel._start()
                if PACED:
                    stream.feed_data(frames[0])
                    async def feed():
                        for point in range(REPEATS):
                            while owner.budget.durable_progress<point: await asyncio.sleep(.005)
                            stream.feed_data(b"".join(frames[1+point*count:1+(point+1)*count]))
                    owner.feeder=asyncio.create_task(feed())
                else:
                    stream.feed_data(b"".join(frames))
                owner.reader=asyncio.create_task(conn._process_incoming_fragments())
                conn._reader_task=owner.reader
                owner.conn=conn
                await self.channel.receive_plist()
                return self
        return Tap()
    def dvt(self,provider):
        base=super().dvt(provider)
        close=base.close
        async def closed():
            await close()
            if hasattr(self,"conn"):
                if hasattr(self,"feeder"):
                    self.feeder.cancel(); await asyncio.gather(self.feeder,return_exceptions=True)
                await self.conn.aclose()
                await asyncio.gather(self.reader,return_exceptions=True)
        base.close=closed
        return base

try:
    if len(sys.argv)>3 and sys.argv[3]=="stream":
        from perfcollectios.stream_worker import main as stream_main
        code=stream_main(sdk_factory=SDK)
    else:
        dvt_api.PmdDvtSDK=SDK
        code=main()
finally: loop.close()
raise SystemExit(code)
