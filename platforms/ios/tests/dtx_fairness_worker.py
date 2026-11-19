"""Actual pinned SDK reader/channel over coalesced in-memory frames. No sockets."""
import asyncio
import json
from pathlib import Path
import sys
import traceback

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))

async def exercise(mode):
    # Same static initialization as the production no-device selftest, before
    # locking down SDK imports (platform metadata may run host-only probes).
    from perfcollectios.environment_check import diagnose_environment
    assert diagnose_environment()["ok"]
    blocked=[]
    def audit(event,args):
        if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.sendmsg",
                     "socket.getaddrinfo","subprocess.Popen","os.system","os.posix_spawn"}:
            frames=traceback.extract_stack(limit=12)
            probe=(event=="socket.bind" and len(args)>1 and args[1]==("::1",0) and
                   any(f.name=="_has_ipv6" and f.filename.replace('\\','/').endswith('/urllib3/util/connection.py') for f in frames))
            if not probe: blocked.append(event)
            raise PermissionError("Offline reader fixture forbids "+event)
    sys.addaudithook(audit)
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.transport import TransportError
    from pymobiledevice3.dtx.connection import DTXConnection
    from pymobiledevice3.dtx.channel import DTXChannel
    from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
    from pymobiledevice3.dtx.fragment import DTXFragment, DTXTransportFlags
    from pymobiledevice3.services.dvt.instruments.tap import TapService
    from pymobiledevice3.services.dvt.instruments.tap import TapMessageChannel
    from pymobiledevice3.dtx.ns_types import NSMutableArray
    from perfcollectios.native_packets import NativePackets, iter_packet_rows
    from types import SimpleNamespace
    sdk=PmdDvtSDK()
    if mode=="baseline":
        # New wrapper exposes exactly the same guard/dispatch without its yield.
        DTXConnection._process_message=getattr(DTXConnection._process_message,"__wrapped__",DTXConnection._process_message)
    class Writer:
        def get_extra_info(self,*a): return None
        def close(self): pass
        async def wait_closed(self): pass
    stream=asyncio.StreamReader()
    conn=DTXConnection(stream,Writer())
    conn._handshake_done.set_result({})
    from perfcollectios.frame_trace_runtime import IDENTIFIER, FrameFault, serial_frame_dispatch
    channel=DTXChannel(4,IDENTIFIER if mode.startswith("frame_") else "com.apple.instruments.server.services.sysmontap",conn)
    conn._channels[4]=channel
    service=TapService(conn.ctx.child(channel=channel))
    if mode.startswith("frame_"):
        from pymobiledevice3.dtx import DTXQueue
        service.messages=DTXQueue(maxsize=2)
    packet_mode=mode in ("packet_controls","packet_mutable","packet_system_first","packet_capture09","packet_heartbeat_burst")
    packets=NativePackets()
    if packet_mode: sdk.bind_native_packets(service,packets)
    received=[]
    gate=asyncio.Event()
    entered=asyncio.Event()
    handler_closed=asyncio.Event()
    if mode=="frame_cancel":
        async def waiting_handler(payload):
            entered.set()
            try: await gate.wait()
            finally: handler_closed.set()
        channel.on_data=waiting_handler
    if mode=="slow_handler":
        async def slow_handler(payload): await gate.wait()
        channel.on_data=slow_handler
    count=32
    if mode=="frame_cancel": count=1
    if packet_mode: count=14
    if mode=="packet_mutable": count=15
    if mode=="packet_system_first": count=17
    if mode=="packet_heartbeat_burst": count=102
    observed09=[]
    if mode=="packet_capture09":
        fixture=json.loads((ROOT/"fixtures/device_observed/ios26_capture09_system_and_controls.json").read_text(encoding="utf-8"))
        observed09=fixture["records"]
        count=len(observed09)+1  # final process row is explicitly synthetic
    def decode(item):
        if isinstance(item,list): return [decode(v) for v in item]
        if isinstance(item,dict):
            if item.get("$type")=="dict": return {decode(k):decode(v) for k,v in item["items"]}
            if item.get("$type")=="list_subclass":
                assert item["python_type"]=="pymobiledevice3.dtx.ns_types.NSMutableArray"
                return NSMutableArray([decode(v) for v in item["items"]])
            raise AssertionError("Unreviewed recorded tag")
        return item
    frames=[]
    for i in range(count):
        data=str(i).encode()
        if packet_mode:
            from bpylist2 import archiver
            control=json.loads((ROOT/"fixtures/device_observed/ios26_capture06_controls.json").read_text(encoding="utf-8"))["packets"]
            value=control[0] if i==0 else control[1]
            if i==count-1: value={"Processes":{42:[42,1048576,"synthetic-process"]}}
            if mode=="packet_mutable":
                if i==count-2:
                    value=NSMutableArray([{"System":NSMutableArray([99,6]),"PerCPUUsage":NSMutableArray([0.0]),"Type":43}])
                if i==count-1:
                    value=NSMutableArray([{"Processes":{42:NSMutableArray([42,1048576,"synthetic-process"])}}])
            if mode=="packet_system_first":
                if i==2:
                    fixture=json.loads((ROOT/"fixtures/device_observed/ios26_capture08_system_and_notices.json").read_text(encoding="utf-8"))
                    stored=next(r["value"] for r in fixture["records"] if r["seq"]==3)
                    value=decode(stored)
                if i==3: value={"k":1024}
            if mode=="packet_capture09" and i<len(observed09):
                value=decode(observed09[i]["value"])
            data=archiver.archive(value)
        message=DTXMessage(DTXMessageType.DATA,payload_data=memoryview(data))
        payload=b"".join(message.chunks())
        fragment=DTXFragment(index=0,count=1,data_size=len(payload),identifier=i+1,
                             conversation_index=0,channel_code=-4,flags=DTXTransportFlags.NONE,payload=memoryview(payload))
        frames.append(b"".join(fragment.chunks()))
    if mode!="cancel": stream.feed_data(b"".join(frames))
    if mode=="wire_budget": sdk.budget.wire_bytes=8*1024*1024
    if mode.startswith("frame_"):
        with serial_frame_dispatch(SimpleNamespace(dtx=conn),FrameFault()):
            channel._start()
    else:
        channel._start()
    async def consume():
        if mode in ("slow_consumer","slow_handler","frame_stalled","frame_pause"): await gate.wait()
        if packet_mode:
            tap=SimpleNamespace(channel=TapMessageChannel(service))
            await sdk.budget.guard(tap.channel.receive_plist())
            packets.phase="first_sample"
            iterator=iter_packet_rows(tap,packets)
            row=await sdk.budget.guard(anext(iterator))
            if "Processes" not in row:
                row=await sdk.budget.guard(anext(iterator))
            received.append(row["Processes"][42][1])
            return
        for _ in range(count):
            kind,value=await service.messages.get()
            assert kind=="data"
            received.append(int(value))
    task=asyncio.create_task(sdk.budget.guard(consume()))
    # Both dispatcher and normal tap consumer are actually waiting before the
    # buffered producer starts, not merely created after it in the ready queue.
    for _ in range(3): await asyncio.sleep(0)
    reader=asyncio.create_task(conn._process_incoming_fragments())
    conn._reader_task=reader
    if mode=="frame_pause":
        asyncio.get_running_loop().call_later(.45,gate.set)
    code="complete"
    try:
        if mode=="frame_cancel":
            await asyncio.wait_for(entered.wait(),1)
            channel._shutdown("fixture explicit stop")
            await asyncio.wait_for(handler_closed.wait(),1)
            task.cancel()
        if mode in ("cancel","cancel_burst"):
            for _ in range(4): await asyncio.sleep(0)
            task.cancel()
        await asyncio.wait_for(task,3)
    except TransportError as exc: code=exc.code
    except asyncio.CancelledError: code="cancelled"
    snapshot=sdk.budget.snapshot()
    pending=list(channel._pending_tasks)
    await conn.aclose()
    for t in pending:
        if not t.done(): t.cancel()
    await asyncio.gather(*pending,return_exceptions=True)
    await asyncio.gather(reader,return_exceptions=True)
    assert not blocked,blocked
    return {"mode":mode,"code":code,"received":received,"expected":count,
            "ordered_exact":received==([1048576] if packet_mode else list(range(count))),
            "device_commands":False,"blocked_io_attempts":blocked,
            "packet_pipeline_provenance":"device-observed controls + synthetic process row" if packet_mode else None,
            "native_packets":packets.snapshot() if packet_mode else None,
            "sdk_source_contract":sdk.source_contract,"dtx":snapshot,
            "channel_handlers_at_stop":len(pending),"fixture_tasks_finished":reader.done() and task.done() and all(t.done() for t in pending)}

if __name__=="__main__":
    print(json.dumps(asyncio.run(exercise(sys.argv[1])),separators=(",",":")))
