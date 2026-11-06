"""Actual SDK channel/service/read-pump with synthetic wire envelopes, no transport."""
from private_replay_refs import private_reference
import asyncio,contextlib,hashlib,importlib,inspect,json,logging,sys,tempfile,types,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from perfcollectios import activity_frame_probe as probe
from perfcollectios.dtx_budget import BudgetState,install_dtx_budget,MAX_QUEUE

HERE=Path('docs-local/ios-native-stop-tail-20261103')

@contextlib.contextmanager
def guarded_sdk():
 modules={key:importlib.import_module('pymobiledevice3.dtx.'+key) for key in ('fragment','channel','connection','fragmenter','structs','reader') if key!='reader'}
 modules['reader']=importlib.import_module('pymobiledevice3.dtx._reader')
 modules['tap']=importlib.import_module('pymobiledevice3.services.dvt.instruments.tap')
 modules['queue_cls']=importlib.import_module('pymobiledevice3.dtx').DTXQueue
 targets=[(modules['fragment'].DTXFragment,'read'),(modules['channel'].DTXChannel,'_enqueue_message'),
  (modules['channel'].DTXChannel,'_shutdown'),(modules['tap'].TapService,'__init__'),
  (modules['connection'].DTXConnection,'_process_message'),(modules['connection'].DTXConnection,'_normalize_reader_exception'),
  (modules['reader'],'MAX_BUFFERED_COUNT'),(modules['reader'],'MAX_BUFFERED_SIZE'),
  (modules['fragmenter'],'MAX_MESSAGE_SIZE'),(modules['structs'],'MAX_MESSAGE_SIZE')]
 with contextlib.ExitStack() as stack:
  for owner,key in targets:stack.enter_context(patch.object(owner,key,inspect.getattr_static(owner,key)))
  state=BudgetState();state.enable_stream();install_dtx_budget(SimpleNamespace(**modules),state)
  yield modules,state

class WireSession:
 def __init__(self,implementation,limits,*,tail=8,ack=True,stop_error=False,cancel_error=False):
  from pymobiledevice3.dtx.connection import DTXConnection
  writer=Mock();writer.wait_closed=AsyncMock();writer.get_extra_info.return_value=None
  self.conn=DTXConnection(asyncio.StreamReader(),writer);self.conn._handshake_done.set_result(None)
  self.impl=implementation;self.limits=limits;self.tail=tail;self.ack=ack;self.stop_error=stop_error;self.cancel_error=cancel_error
  self.sent=0;self.requests=[];self.cancel_reply_at=None;self.counter=0;self.jobs=[]
  self.session=implementation._make_sdk_session(None,limits,python_parser=False)
  self.conn.send_dispatch=self.dispatch
  async def acquire():
   from pymobiledevice3.dtx.channel import DTXChannel
   from pymobiledevice3.services.dvt.instruments.tap import TapService,TapChannel
   self.channel=DTXChannel(2,'com.apple.instruments.server.services.activitytracetap',self.conn)
   self.conn._channels[2]=self.channel
   service=TapService(self.conn.ctx.child(channel=self.channel));self.conn._services[2]=service
   wrapper=TapChannel(None,self.channel.identifier);wrapper._service=service
   self.session.tap._channel=wrapper;self.channel._start()
   return service
  self.session.tap._service_ref=acquire
 async def dispatch(self,channel_code,method,args,expects_reply=True):
  self.counter+=1;identifier=self.counter;self.requests.append((method,expects_reply))
  if expects_reply:self.conn._pending_replies[identifier]=asyncio.get_running_loop().create_future()
  if method=='stop':
   if self.stop_error:raise RuntimeError('injected stop send failure')
   self.jobs.append(asyncio.create_task(self.emit_tail()))
  if method=='_channelCanceled:':
   if self.cancel_error:
    self.conn._pending_replies.pop(identifier,None) # Same cleanup as SDK send failure.
    raise RuntimeError('injected cancel failure')
   if self.ack:self.jobs.append(asyncio.create_task(self.reply_after_tail(identifier)))
  return identifier
 def wire(self,payload=None,*,notice=False,reply_id=None):
  from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
  from pymobiledevice3.dtx.fragment import DTXFragment
  self.sent+=1
  message=DTXMessage(type=DTXMessageType.OK if reply_id is not None else (DTXMessageType.OBJECT if notice else DTXMessageType.DATA),
   channel_code=0 if reply_id is not None else -2,identifier=reply_id or 1000+self.sent,conversation_index=1 if reply_id is not None else 0)
  if reply_id is None:
   if notice:message.payload=payload
   else:message.payload_data=memoryview(payload)
  raw=b''.join(message.chunks())
  f=DTXFragment(index=0,count=1,data_size=len(raw),identifier=message.identifier,channel_code=message.channel_code,
                conversation_index=message.conversation_index,payload=memoryview(raw))
  self.conn._reader.feed_data(b''.join(f.chunks()))
 async def emit_tail(self):
  await asyncio.sleep(0)
  for i in range(self.tail):self.wire({'notice':'tail','i':i} if i%2 else b'\0\xc0',notice=bool(i%2))
 async def reply_after_tail(self,identifier):
  await asyncio.sleep(.01)
  self.cancel_reply_at=asyncio.get_running_loop().time();self.wire(reply_id=identifier)
 async def start(self):
  await self.session.start();self.conn._reader_task=asyncio.create_task(self.conn._process_incoming_fragments())
 async def cleanup(self):
  for job in self.jobs:
   if not job.done():job.cancel()
  await asyncio.gather(*self.jobs,return_exceptions=True)
  await self.conn.aclose()
  if hasattr(self.session,'cleanup_observers'):self.session.cleanup_observers()

def baseline_module():
 name='perfcollectios._stop_tail_before';module=types.ModuleType(name);module.__file__=str(HERE/'baseline/activity_frame_probe.py')
 sys.modules[name]=module;exec(compile(Path(module.__file__).read_bytes(),module.__file__,'exec'),module.__dict__);return module

class StopTailTests(unittest.TestCase):
 def test_before_reproduces_actual_QueueFull_after_noop_close_and_suppressed_error(self):
  async def scenario():
   old=baseline_module()
   with guarded_sdk() as (modules,state):
    h=WireSession(old,old.Limits(),tail=8)
    try:
     await h.start();await h.session.close();await asyncio.sleep(.06)
     errors=[x for x in state.snapshot()['events'] if x['kind']=='reader_exception']
     self.assertTrue(any(x['error']['exception_type']=='QueueFull' for x in errors),errors)
     self.assertIsNone(h.session.source_error)
     self.assertEqual(h.channel._queue.maxsize,2);self.assertEqual(MAX_QUEUE,8)
     self.assertNotIn(('_channelCanceled:',True),h.requests)
     receipt={'baseline_probe_sha256':hashlib.sha256((HERE/'baseline/activity_frame_probe.py').read_bytes()).hexdigest(),
      'real_SDK_channel_queue_capacity':2,'outer_guard_upper_bound':8,'wire_reader_errors':errors,
      'source_error':h.session.source_error,'stop_requests':h.requests,'SDK_TapChannel_close_is_noop':True,'device_operations':False}
     (HERE/'before-fault.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
    finally:await h.cleanup()
  asyncio.run(scenario())

 def test_after_real_cancel_reply_with_tail_consumer_no_queue_growth(self):
  async def scenario():
   with guarded_sdk() as (modules,state):
    h=WireSession(probe,probe.Limits(),tail=12);seen=[]
    try:
     await h.start();stop=asyncio.create_task(h.session.close())
     while not stop.done() or h.session.has_stop_tail_pending():
      try:seen.append(await asyncio.wait_for(h.session.read(),.02))
      except Exception as exc:
       if type(exc).__name__ in ('QueueShutDown',) or isinstance(exc,EOFError):break
       if isinstance(exc,TimeoutError):continue
       raise
     await stop
     self.assertEqual(len(seen),12);self.assertIsNone(h.session.source_error)
     self.assertEqual(h.channel._queue.maxsize,2);self.assertEqual(h.session.service.messages.maxsize,2)
     self.assertTrue(h.channel._closed);self.assertNotIn(2,h.conn._channels)
     self.assertIn(('_channelCanceled:',True),h.requests)
     self.assertFalse([e for e in state.snapshot()['events'] if e['kind']=='reader_exception'])
     self.assertEqual(h.session.stop_integrity['status'],'local_cancel_reply_and_queues_drained')
     (HERE/'after-channel.json').write_text(json.dumps({'received_tail_messages':len(seen),'wire_budget':state.snapshot(),
      'integrity':h.session.stop_integrity,'events':h.session.stop_trace,'device_operations':False},indent=2),encoding='utf-8')
    finally:await h.cleanup()
  asyncio.run(scenario())

 def test_reader_exception_while_closing_is_not_suppressed(self):
  async def scenario():
   with guarded_sdk() as (modules,state):
    h=WireSession(probe,probe.Limits(),tail=0)
    try:
     await h.start();h.session.closing=True;h.session.observe_source_error(asyncio.QueueFull())
     self.assertEqual(h.session.source_error['code'],'source_overflow')
     self.assertTrue(h.session.source_error['closing'])
     with self.assertRaises(probe.ProbeError):await h.session.close()
     self.assertEqual(h.session.stop_integrity['status'],'failed')
    finally:await h.cleanup()
  asyncio.run(scenario())

 def test_no_cancel_reply_and_stop_failure_are_bounded_and_explicit(self):
  async def scenario():
   for kwargs in ({'ack':False},{'stop_error':True},{'cancel_error':True}):
    with guarded_sdk() as (modules,state):
     h=WireSession(probe,probe.Limits(close_s=.05),tail=0,**kwargs)
     try:
      await h.start()
      with self.assertRaises(Exception):await probe._await_bounded(h.session.close(),.05,'source_stop')
      self.assertEqual(h.session.stop_integrity['status'],'failed');self.assertTrue(h.channel._closed)
      if kwargs.get('ack') is not False:self.assertIsNotNone(h.session.source_error)
     finally:await h.cleanup()
  asyncio.run(scenario())

 def test_late_notification_before_observer_release_fails_close_integrity(self):
  async def scenario():
   with guarded_sdk() as (modules,state):
    h=WireSession(probe,probe.Limits(),tail=0)
    try:
     await h.start();await h.session.close()
     h.wire({'notice':'late after cancel reply'},notice=True);await asyncio.sleep(.02)
     self.assertEqual(h.session.source_error['code'],'source_post_cancel_message')
    finally:await h.cleanup()
  asyncio.run(scenario())

 def test_same_capture_pipeline_persists_and_decodes_stop_tail(self):
  async def scenario(output):
   with guarded_sdk() as (modules,state):
    h=WireSession(probe,probe.Limits(duration_s=.04),tail=8);events=[]
    c={'execute':True,'allow_all_process':True,'review':'offline-real-SDK-stop-tail','app_id':'com.offline.test','pid':4255,
       'transport':{'kind':'usb','serial':'no-device'},'synthetic':True,'derivation_backend':'native-frames-v1',
       'output':str(output),'limits':{'duration_s':.04}}
    try:
     result=await probe.run_capture(c,emit=events.append,session_factory=lambda *args:h.session)
     # run_capture starts session; start read pump only once the service exists.
     return result,h,state
    finally:await h.cleanup()
  # The raw close fixture's pump must start with Session.start in this path.
  original=WireSession.__init__
  def init(self,*args,**kw):
   original(self,*args,**kw);start=self.session.start
   async def started():
    await start();self.conn._reader_task=asyncio.create_task(self.conn._process_incoming_fragments())
   self.session.start=started
  with tempfile.TemporaryDirectory() as temp,patch.object(WireSession,'__init__',init):
   output=Path(temp)/'capture';r,h,state=asyncio.run(scenario(output))
   self.assertEqual(r['status'],'completed',r.get('pipeline_errors'))
   self.assertEqual(r['stop_tail']['received_messages'],8);self.assertEqual(r['stop_tail']['confirmed_messages'],8)
   self.assertEqual(r['counts']['data_payloads'],4);self.assertEqual(r['counts']['decoded_notifications'],4)
   self.assertEqual(r['native_derivation']['decode_status'],'completed')
   self.assertEqual(r['source_termination']['integrity']['status'],'local_cancel_reply_and_queues_drained')

 def test_slow_persistence_preserves_tail_and_original_queue_bounds(self):
  async def scenario(output):
   with guarded_sdk() as (modules,state):
    limits=probe.Limits(duration_s=.04,pending_messages=2);h=WireSession(probe,limits,tail=16)
    start=h.session.start
    async def started():
     await start();h.conn._reader_task=asyncio.create_task(h.conn._process_incoming_fragments())
    h.session.start=started
    original_raw=probe._Output.write_raw;original_index=probe._Output._append_index
    def slow(self,*args):
     import time
     time.sleep(.012);return original_raw(self,*args)
    def indexed(self,record):original_index(self,record);state.mark_durable_progress()
    c={'execute':True,'allow_all_process':True,'review':'offline-slow-tail','app_id':'com.offline.test','pid':4255,
       'transport':{'kind':'usb','serial':'no-device'},'synthetic':True,'derivation_backend':'native-frames-v1',
       'output':str(output),'limits':vars(limits)}
    try:
     with patch.object(probe._Output,'write_raw',slow),patch.object(probe._Output,'_append_index',indexed):
      result=await probe.run_capture(c,emit=lambda e:None,session_factory=lambda *args:h.session)
     self.assertEqual(result['status'],'completed',result.get('pipeline_errors'))
     self.assertEqual(result['stop_tail']['confirmed_messages'],16);self.assertGreater(result['source_read_gate_waits'],0)
     self.assertEqual(h.channel._queue.maxsize,2);self.assertEqual(h.session.service.messages.maxsize,2)
    finally:await h.cleanup()
  with tempfile.TemporaryDirectory() as temp:asyncio.run(scenario(Path(temp)/'slow'))

 def test_peer_shutdown_with_queued_DATA_is_visible(self):
  async def scenario():
   with guarded_sdk() as (modules,state):
    h=WireSession(probe,probe.Limits(),tail=0)
    try:
     await h.start()
     from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
     message=DTXMessage(type=DTXMessageType.DATA,channel_code=2);message.payload_data=memoryview(b'queued')
     h.channel._queue.put_nowait(message);h.session.closing=True
     await h.conn._on_channel_cancelled(-2)
     self.assertEqual(h.session.source_error['code'],'source_shutdown_pending')
     self.assertEqual(h.session.source_error['owned_queue_snapshot']['channel_qsize'],1)
    finally:await h.cleanup()
  asyncio.run(scenario())

 def test_120_recorded_stream_native_decode_and_stop_tail_on_actual_SDK(self):
  from perfcollectios import frame_presented_stats as stats
  from test_native_activity_realtime import notice,normalized
  source=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-native-120-real-20261103-112207/evidence')
  before=stats.hashes(source)
  with stats.reader_module() as reader:
   origin=reader._load_json(source/'manifest.json',1024**2,'manifest');prepared=reader._prepare_source(source,origin,reader.Limits())
  packets=[]
  with (source/'payloads.bin').open('rb') as stream:
   for e in prepared['index']:
    if e['kind']=='plist':packets.append(('plist',notice(e.get('time_mapping'))));continue
    r=e['raw_ref'];stream.seek(r['offset']);b=stream.read(r['length']);self.assertEqual(stats.sha(b),r['sha256']);packets.append(('data',b))
  async def scenario(output):
   with guarded_sdk() as (modules,state):
    limits=probe.Limits(duration_s=2);h=WireSession(probe,limits,tail=8);events=[]
    started=h.session.start
    tail_done=asyncio.Event();original_tail=h.emit_tail;original_reply=h.reply_after_tail
    async def initial():
     for kind,payload in packets:
      h.wire(payload,notice=kind=='plist');await asyncio.sleep(.0005)
    async def start():
     await started();h.conn._reader_task=asyncio.create_task(h.conn._process_incoming_fragments())
     h.initial_job=asyncio.create_task(initial());h.jobs.append(h.initial_job)
    h.session.start=start
    async def ordered_tail():
     await h.initial_job;await original_tail();tail_done.set()
    async def ordered_reply(identifier):
     await tail_done.wait();await original_reply(identifier)
    h.emit_tail=ordered_tail;h.reply_after_tail=ordered_reply
    original_index=probe._Output._append_index
    def indexed(self,record):original_index(self,record);state.mark_durable_progress()
    c={'execute':True,'allow_all_process':True,'review':'offline-120-real-SDK-tail','app_id':private_reference('capture_case_2'),'pid':4255,
       'transport':{'kind':'usb','serial':'no-device'},'synthetic':True,'derivation_backend':'native-frames-v1',
       'output':str(output),'limits':vars(limits)}
    try:
     with patch.object(probe._Output,'_append_index',indexed):r=await probe.run_capture(c,emit=events.append,session_factory=lambda *args:h.session)
     self.assertEqual(r['status'],'completed',r.get('pipeline_errors'))
     self.assertEqual(len(events),564);self.assertEqual(r['native_derivation']['decode_status'],'completed')
     self.assertGreaterEqual(r['stop_tail']['confirmed_messages'],8);self.assertEqual(r['counts']['messages'],len(packets)+8)
     self.assertEqual(r['source_cutoff']['last_received_seq']+r['stop_tail']['confirmed_messages'],len(packets)+8)
     self.assertEqual(r['pipeline']['event_derivation']['remaining_messages'],0)
     self.assertFalse([e for e in state.snapshot()['events'] if e['kind']=='reader_exception'])
     expected=[json.loads(line) for line in (source/'events.jsonl').read_bytes().splitlines()]
     self.assertEqual(normalized(events),normalized(expected))
     receipt={'device_operations':False,'origin_hashes':before,'origin_status':origin['status'],
      'origin_capture_status':origin['capture_status'],'origin_derivation_status':origin['derivation_status'],
      'new_native_events_equal':True,'source_packets':len(packets),'tail_messages':8,'wire_budget':state.snapshot(),'manifest':r}
     (HERE/'120-wire-tail.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
    finally:await h.cleanup()
  with tempfile.TemporaryDirectory() as temp:asyncio.run(scenario(Path(temp)/'120'))
  self.assertEqual(stats.hashes(source),before)

 def test_stop_tail_obeys_unchanged_source_message_limit(self):
  async def scenario(output):
   with guarded_sdk() as (modules,state):
    limits=probe.Limits(duration_s=.03,messages=3);h=WireSession(probe,limits,tail=8)
    start=h.session.start
    async def started():
     await start();h.conn._reader_task=asyncio.create_task(h.conn._process_incoming_fragments())
    h.session.start=started
    c={'execute':True,'allow_all_process':True,'review':'offline-tail-fixed-limit','app_id':'com.offline.test','pid':4255,
      'transport':{'kind':'usb','serial':'no-device'},'synthetic':True,'derivation_backend':'native-frames-v1',
      'output':str(output),'limits':vars(limits)}
    try:
     r=await probe.run_capture(c,emit=lambda e:None,session_factory=lambda *args:h.session)
     self.assertEqual(r['status'],'failed');self.assertEqual(r['counts']['messages'],3)
     self.assertEqual(r['durability']['confirmed_source_messages'],3)
     self.assertTrue(any(e['code']=='budget_exceeded' for e in r['pipeline_errors']))
     lines=[json.loads(x) for x in (output/'payloads.jsonl').read_bytes().splitlines()]
     self.assertEqual([e['seq'] for e in lines],[1,2,3])
    finally:await h.cleanup()
  with tempfile.TemporaryDirectory() as temp:asyncio.run(scenario(Path(temp)/'bounded'))

if __name__=='__main__':unittest.main()
