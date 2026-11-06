"""Device-free actual SDK DTX channel workload with saved M2 payloads; never opens USB."""
from private_replay_refs import private_reference
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import sys
import threading
import time
import types
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src')]
from perfcollectios.frame_trace_source import FrameTraceSource,Limits
from perfcollectios.frame_trace_runtime import frame_fault_for,serial_frame_dispatch,IDENTIFIER

INPUT=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-frame-M2-real-20261029/evidence')


async def run(mode,output):
    from perfcollectios.dvt_api import PmdDvtSDK
    from pymobiledevice3.dtx.channel import DTXChannel
    from pymobiledevice3.dtx.message import DTXMessageType,DTXTransportFlags
    from pymobiledevice3.exceptions import ConnectionTerminatedError
    sdk=PmdDvtSDK()  # Guard installation/import only; connect/dvt never called.
    refs=[json.loads(line) for line in (INPUT/'chunks.jsonl').read_text(encoding='utf-8').splitlines()]
    original=(INPUT/'trace.bin').read_bytes();start=json.loads((INPUT/'manifest.json').read_text(encoding='utf-8'))['capture_start_monotonic_ns']
    blocks=[original[r['offset']:r['offset']+r['length']] for r in refs]
    schedule=[(r['host_received_monotonic_ns']-start)/1e9 for r in refs]
    # Saved timestamps are source observations, not wire arrival times. Additional
    # traffic after polling begins is explicitly synthetic, shaped like the saved burst.
    if mode not in ('paced_only','stop'):
        extra=40 if mode=='overload' else 12
        blocks+= [blocks[14]]*extra
        schedule+=[1.02+i*(0 if mode=='overload' else .008) for i in range(extra)]
    conn=types.SimpleNamespace(logger=logging.getLogger('m2-channel-fixture'))
    provider=types.SimpleNamespace(dtx=conn,_perfcollect_frame_budget=sdk.budget)
    rx=asyncio.Queue(maxsize=2);closed=asyncio.Event();producer=None;handler_peak=0;channel=None
    stopped=threading.Event();call_counts={'metadata':0,'close':0};data_errors=[];hook_restored=False

    class Meta:
        async def open(self):pass
        async def close(self):call_counts['close']+=1
        async def codes(self):return '0x07020008 TRACE_LOST_EVENTS\n'
        async def time_config(self):return {'numer':125,'denom':3,'mach_absolute_time':2**63+3}
        async def snapshot(self):
            call_counts['metadata']+=1
            if call_counts['metadata']>1:
                await asyncio.sleep(.4)
                if closed.is_set():raise ConnectionTerminatedError('Connection closed')
            return {'bundle_pid':2644,'processes':[{'pid':2644,'app_id':private_reference('capture_case_1'),'process_instance':None,'threads':None}]}
    class Tap:
        async def start(self):
            nonlocal channel,producer,handler_peak,hook_restored
            async def receive(data):await rx.put(data)
            channel=DTXChannel(1,IDENTIFIER,conn);channel.on_data=receive;channel.on_closed=lambda *args:closed.set()
            if mode=='baseline':channel._start()
            else:
                self.fault=frame_fault_for(provider)
                original_reader=DTXChannel._reader_loop
                with serial_frame_dispatch(provider,self.fault):channel._start()
                hook_restored=DTXChannel._reader_loop is original_reader
            async def deliver():
                nonlocal handler_peak
                begun=time.monotonic()
                try:
                    for index,(block,delay) in enumerate(zip(blocks,schedule)):
                        await asyncio.sleep(max(0,begun+delay-time.monotonic()))
                        message=types.SimpleNamespace(channel_code=1,type=DTXMessageType.DATA,payload_data=block,
                            transport_flags=DTXTransportFlags(0),conversation_index=0,identifier=index)
                        channel._enqueue_message(message)
                        handler_peak=max(handler_peak,sum(not t.done() for t in channel._pending_tasks))
                        await asyncio.sleep(0)  # Same fairness boundary as installed guard.
                        handler_peak=max(handler_peak,sum(not t.done() for t in channel._pending_tasks))
                except BaseException as exc:
                    if isinstance(exc,asyncio.CancelledError):return
                    data_errors.append({'type':type(exc).__name__,'code':getattr(exc,'code',None),'reason':str(exc)})
                    channel._shutdown('fixture input budget closure')
            producer=asyncio.create_task(deliver())
        async def read(self):
            while True:
                if closed.is_set() and rx.empty():raise ConnectionTerminatedError('Connection closed')
                try:return await asyncio.wait_for(rx.get(),.025)
                except TimeoutError:continue
        async def close(self):
            if producer is not None:producer.cancel();await asyncio.gather(producer,return_exceptions=True)
            channel._shutdown('owned fixture close')
            if getattr(channel,'_reader_task',None) is not None:
                await asyncio.gather(channel._reader_task,return_exceptions=True)
            if hasattr(self,'fault'):self.fault.restore()
    cls=FrameTraceSource
    if mode=='baseline':
        module=types.ModuleType('perfcollectios._m2_before_source');module.__package__='perfcollectios';sys.modules[module.__name__]=module
        with zipfile.ZipFile(ROOT/'docs-local/ios-frame-M2-repair-20261029/before-M2-repair.zip') as z:
            exec(compile(z.read('src/perfcollectios/frame_trace_source.py'),'before_m2_source.py','exec'),module.__dict__)
        cls=module.FrameTraceSource
    tap=Tap();meta=Meta()
    source=cls(provider,output,app_id=private_reference('capture_case_1'),pid=2644,mode='capture',execution='synthetic',
        filters=[{'class':49,'subclass':128,'reason':'saved M2 payload scheduling replay only'}],review='synthetic',
        limits=Limits(duration_s=3,stage_s=.5),
        metadata_factory=lambda *a,**kw:meta,tap_factory=lambda *a,**kw:tap)
    async def ack(ref):
        if mode=='overload':await asyncio.sleep(.2)
        if mode=='slow_disk':await asyncio.sleep(.03) # Async durable-consumer stall; disk fsync is real.
        if mode=='stop' and ref['seq']==3:stopped.set()
        return {'durable':True}
    result=await source.run(ack,stopped)
    actual=(output/'trace.bin').read_bytes()
    prefix=actual[:len(original)]==original if result['chunks']>=15 else actual==b''.join(blocks[:result['chunks']])
    return {'mode':mode,'device_commands':False,'status':result['status'],'first_error':result['first_error'],
            'chunks':result['chunks'],'ack':result['consumer_acknowledged_chunks'],'raw_prefix_matches':prefix,
            'handler_peak':handler_peak,'reader_hook_restored':hook_restored,'metadata_polls':call_counts['metadata'],'pipeline':result.get('frame_pipeline'),
            'producer_errors':data_errors,'dtX_error':str(sdk.budget.error) if sdk.budget.error else None,
            'input_scope':'Recorded source observation timing plus explicitly synthetic post-poll continuation, not original DTX wire timing'}


if __name__=='__main__':
    if sys.platform=='win32':
        import ctypes;ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    report=asyncio.run(run(sys.argv[1],Path(sys.argv[2])))
    Path(sys.argv[2],'replay-result.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report),flush=True)
