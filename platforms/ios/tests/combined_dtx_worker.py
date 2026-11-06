"""Actual SDK reader and independent Tap/Graphics services; in-memory frames only."""
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import traceback
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))

async def exercise(include_network=False):
    from perfcollectios.environment_check import diagnose_environment
    assert diagnose_environment()["ok"]
    blocked=[]
    def audit(event,args):
        if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.getaddrinfo","subprocess.Popen","os.system"}:
            probe=(event=="socket.bind" and args[1]==("::1",0) and any(f.name=="_has_ipv6" for f in traceback.extract_stack()))
            if not probe: blocked.append(event)
            raise PermissionError("No-device DTX fixture prohibits "+event)
    sys.addaudithook(audit)
    from perfcollectios.dvt_api import PmdDvtSDK
    from pymobiledevice3.dtx.connection import DTXConnection
    from pymobiledevice3.dtx.channel import DTXChannel
    from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
    from pymobiledevice3.dtx.fragment import DTXFragment,DTXTransportFlags
    from pymobiledevice3.services.dvt.instruments.tap import TapService,TapMessageChannel
    from pymobiledevice3.services.dvt.instruments.graphics import GraphicsService,Graphics
    from bpylist2 import archiver
    from types import SimpleNamespace
    sdk=PmdDvtSDK(); sdk.prepare_graphics()
    class Writer:
        def get_extra_info(self,*a): return None
        def close(self): pass
        async def wait_closed(self): pass
        def write(self,data): pass
        async def drain(self): pass
    reader=asyncio.StreamReader(); conn=DTXConnection(reader,Writer()); conn._handshake_done.set_result({})
    channels=[DTXChannel(4,"com.apple.instruments.server.services.sysmontap",conn),DTXChannel(5,GraphicsService.IDENTIFIER,conn)]
    for channel in channels: conn._channels[channel.code]=channel
    tap=TapService(conn.ctx.child(channel=channels[0])); graphics=GraphicsService(conn.ctx.child(channel=channels[1]))
    parent=SimpleNamespace(dtx=conn)
    async def connected(): pass
    parent.connect=connected
    graph=Graphics(parent,service=graphics); tap_channel=TapMessageChannel(tap)
    count=6 if include_network else 16; frames=[]
    def pair_frames(index):
        result=[]
        for code in (4,5):
            value={"Processes":{42:[42,index]}} if code==4 else {"CoreAnimationFramesPerSecond":index}
            message=DTXMessage(DTXMessageType.DATA if code==4 else DTXMessageType.OBJECT,payload_data=memoryview(archiver.archive(value)))
            payload=b"".join(message.chunks())
            fragment=DTXFragment(index=0,count=1,data_size=len(payload),identifier=index*2+code,
                conversation_index=0,channel_code=-code,flags=DTXTransportFlags.NONE,payload=memoryview(payload))
            result.append(b"".join(fragment.chunks()))
        return result
    for index in range(count): frames.extend(pair_frames(index))
    got={"sysmon":[],"graphics":[]}
    peer_task=None; network_task=None; requests=[]
    if include_network:
        sdk.prepare_network()
        from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatisticsService,NetworkStatistics
        channel=DTXChannel(6,NetworkStatisticsService.IDENTIFIER,conn); channels.append(channel); conn._channels[6]=channel
        service=NetworkStatisticsService(conn.ctx.child(channel=channel))
        network=NetworkStatistics(parent,[42],interval_ms=10); network._service=service
        outgoing=asyncio.Queue(maxsize=1)
        original=conn._send_message
        async def track(message):
            await original(message)
            await outgoing.put((message.identifier,message.payload))
        conn._send_message=track
        async def peer():
            sample=0
            for index in range(count):
                identifier,selector=await outgoing.get(); requests.append(selector)
                payload={}
                if selector=="sampleAttributes:forPIDs:":
                    payload={42:{"pid":42,"net.rx.bytes":sample*10,"net.tx.bytes":sample*20}}
                    sample+=1
                message=DTXMessage(DTXMessageType.OBJECT,payload_data=memoryview(archiver.archive(payload)))
                data=b"".join(message.chunks())
                reply=DTXFragment(index=0,count=1,data_size=len(data),identifier=identifier,
                    conversation_index=1,channel_code=6,flags=DTXTransportFlags.NONE,payload=memoryview(data))
                # Unsolicited source updates and a correlated RPC reply travel
                # through the same actual reader, not fake service callbacks.
                reader.feed_data(b"".join(pair_frames(index))+b"".join(reply.chunks()))
        async def consume_network():
            got["network"]=[]
            await network.__aenter__()
            iterator=network.__aiter__()
            try:
                for _ in range(3): got["network"].append((await anext(iterator))[42]["net.rx.bytes"])
            finally:
                await iterator.aclose(); await network.__aexit__(None,None,None)
        peer_task=asyncio.create_task(peer()); network_task=asyncio.create_task(consume_network())
    async def consume_tap():
        for _ in range(count): got["sysmon"].append((await tap_channel.receive_plist())["Processes"][42][1])
    async def consume_graphics():
        iterator=graph.__aiter__()
        try:
            for _ in range(count): got["graphics"].append((await anext(iterator))["CoreAnimationFramesPerSecond"])
        finally: await iterator.aclose()
    for channel in channels: channel._start()
    consumers=[asyncio.create_task(consume_tap()),asyncio.create_task(consume_graphics())]
    for _ in range(3): await asyncio.sleep(0)
    if not include_network: reader.feed_data(b"".join(frames))
    task=asyncio.create_task(conn._process_incoming_fragments()); conn._reader_task=task
    try: await asyncio.wait_for(asyncio.gather(*consumers,*([peer_task,network_task] if include_network else [])),3)
    finally: await conn.aclose(); await asyncio.gather(task,return_exceptions=True)
    expected={"sysmon":list(range(count)),"graphics":list(range(count))}
    if include_network: expected["network"]=[10,20,30]
    assert not blocked and got==expected,(got,requests)
    modules=["dtx_service.py","dtx_service_provider.py","dtx/connection.py","dtx/channel.py","services/dvt/instruments/graphics.py"]
    base=Path(sys.modules["pymobiledevice3"].__file__).parent
    if include_network: modules.append("services/dvt/instruments/network_statistics.py")
    return {"device_commands":False,"execution":"actual pinned SDK dual-channel in-memory frames", "one_parent_dtx":True,
        "channels":[c.code for c in channels],"received":got,"queue_limits":[tap.messages.maxsize,graphics.events.maxsize],
        "network_rpc_requests":requests,"pending_replies_after_sampling":len(conn._pending_replies),
        "dtx":sdk.budget.snapshot(),"blocked_io_attempts":blocked,"source_sha256":{name:hashlib.sha256((base/name).read_bytes()).hexdigest() for name in modules}}

if __name__=="__main__": print(json.dumps(asyncio.run(exercise(len(sys.argv)>1 and sys.argv[1]=="network"))))
