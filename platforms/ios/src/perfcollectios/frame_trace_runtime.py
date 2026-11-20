"""Standalone CoreProfile scheduling; shared production DTX guards stay untouched."""
import asyncio
from contextlib import contextmanager
import inspect
import time
from .transport import TransportError

IDENTIFIER='com.apple.instruments.server.services.coreprofilesessiontap'


class FrameFault:
    def __init__(self,budget=None):
        self.budget=budget;self.first=None;self.stage=None;self.when_ns=None;self.secondary=[]
        self._reject=None
        if budget is not None:
            self._reject=budget.reject
            def reject(reason,evidence=None):
                error=self._reject(reason,evidence)
                self.observe(error,'dtx_guard')
                return error
            self._wrapped=reject;budget.reject=reject

    def observe(self,error,stage):
        if self.first is None:
            self.first=error;self.stage=stage;self.when_ns=time.monotonic_ns()
        elif error is not self.first and len(self.secondary)<16:
            self.secondary.append({'stage':stage,'code':getattr(error,'code',None),'error_type':type(error).__name__})

    def check(self):
        if self.budget is not None and self.budget.error is not None:
            self.observe(self.budget.error,'dtx_guard')
        return self.first

    def exception(self):
        error=self.check()
        if error is None:return None
        if isinstance(error,TransportError):
            error.evidence={**(error.evidence or {}),'stage':self.stage,'first_observed_monotonic_ns':self.when_ns,
                            'secondary_errors':list(self.secondary)}
            return error
        from .frame_trace_source import error_record
        record=error_record(error,self.stage)
        wrapped=TransportError(record['code'],record['reason'],evidence={
            'stage':self.stage,'native_error_type':record['error_type'],
            'first_observed_monotonic_ns':self.when_ns,'secondary_errors':list(self.secondary)})
        wrapped.__cause__=error
        return wrapped

    def restore(self):
        if self.budget is not None and getattr(self.budget,'reject',None) is self._wrapped:
            self.budget.reject=self._reject


def frame_fault_for(provider):
    old=getattr(provider,'_perfcollect_frame_fault',None)
    if old is not None:return old
    budget=getattr(provider,'_perfcollect_frame_budget',None)
    if budget is None:
        try:connection=provider.dtx
        except (AttributeError,RuntimeError):connection=None
        if connection is None:return FrameFault()
        # Pinned, worker-local guard closure. No global source/SDK edits.
        from pymobiledevice3.dtx.channel import DTXChannel
        hook=DTXChannel._enqueue_message
        if hook.__module__=='perfcollectios.dtx_budget':
            budget=inspect.getclosurevars(hook).nonlocals.get('state')
    fault=FrameFault(budget)
    try:provider._perfcollect_frame_fault=fault
    except AttributeError:pass
    return fault


@contextmanager
def serial_frame_dispatch(provider,fault,*,ingress=None,gap_marker=None):
    """Only a newly opened CoreProfile channel on this connection uses sequential dispatch.

    Formal capture has its own ingress budget. The standalone tap retains the
    shared queue guard. Both keep the two-slot SDK receive queue and wire guards.
    The installed coroutine is scoped to the newly acquired channel.
    """
    from pymobiledevice3.dtx.channel import DTXChannel
    try:connection=provider.dtx
    except (AttributeError,RuntimeError):
        yield
        return
    original=DTXChannel._reader_loop
    async def reader(channel):
        if channel.identifier!=IDENTIFIER or channel._connection is not connection:
            return await original(channel)
        try:
            while not channel._closed:
                message=await channel._queue.get()
                # This channel is sequential. Handling inline lets a ready handler
                # drain messages on its reader's turn. SDK shutdown cancels that
                # reader, including any await inside the handler.
                if ingress is not None:
                    ingress.dequeue(message)
                    ingress.active = True
                try:
                    await channel._handle_message(message)
                    if (ingress is not None and ingress.first_drop is not None and
                            not ingress.marker_sent and channel._queue.empty()):
                        await ingress.gap_sink(gap_marker)
                        ingress.marker_sent = True
                finally:
                    if ingress is not None:
                        ingress.active = False
                if fault.check() is not None:break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            fault.observe(exc,'frame_channel_dispatch')
        finally:
            if not channel._closed:channel._shutdown('owned frame sequential dispatcher ended')
    DTXChannel._reader_loop=reader
    try:yield
    finally:DTXChannel._reader_loop=original


async def capture_pipeline(source,tap,metadata,emit,stop,manifest,binary,chunks):
    """Continuously drain while one writer commits and a separate identity poll awaits.

    Raw receive2 -> bounded FIFO8/16MiB -> single writer+ACK. No extra
    handlers, unbounded executor jobs, source reconnect or shared guard widening.
    """
    from .frame_trace_source import encode_json,_StopRequested
    import hashlib
    fault=getattr(tap,'fault',None) or frame_fault_for(source.dvt)
    queue=asyncio.Queue(maxsize=8);bytes_pending=0;peak_bytes=0;peak_messages=0
    wake=asyncio.Event();producer_done=False;halting=False;acquired=0;acquired_bytes=0;map_polls=0
    started=time.monotonic_ns();manifest['capture_start_monotonic_ns']=started
    deadline=min(time.monotonic()+source.limits.duration_s,source._overall_deadline)
    stats={'pending_message_limit':8,'pending_byte_limit':16*1024**2,'backpressure_wait_s':.25,
           'sdk_receive_messages':2,'shared_dtx_channel_limit':8,'frame_dispatch_handlers':1}
    manifest['frame_pipeline']=stats

    async def produce():
        nonlocal bytes_pending,peak_bytes,peak_messages,producer_done,acquired,acquired_bytes
        try:
            while not halting and not stop.is_set() and time.monotonic()<deadline:
                task=asyncio.create_task(tap.read())
                try:
                    read_deadline=min(time.monotonic()+source.limits.read_s,deadline)
                    while not task.done() and time.monotonic()<read_deadline:
                        await asyncio.wait((task,),timeout=max(0,read_deadline-time.monotonic()))
                    if not task.done():
                        if read_deadline==deadline:break
                        raise TransportError('timeout','Frame drain read deadline exceeded')
                    block=task.result()
                finally:
                    if not task.done():
                        task.cancel();await asyncio.wait((task,),timeout=.05)
                    if not task.done():
                        source._unsettled.append('frame_drain_read')
                        task.add_done_callback(lambda t:None if t.cancelled() else t.exception())
                    elif not task.cancelled():task.exception()
                if type(block) is not bytes:raise TransportError('protocol_error','Frame raw block must be bytes')
                if len(block)>source.limits.block_bytes:raise TransportError('budget_exceeded','Frame drain block budget exceeded')
                acquired+=1;acquired_bytes+=len(block)
                received=time.monotonic_ns();wait_until=time.monotonic()+.25
                while queue.full() or bytes_pending+len(block)>16*1024**2:
                    if halting or stop.is_set():return
                    if time.monotonic()>=wait_until:raise TransportError('budget_exceeded','Bounded frame drain FIFO backpressure expired')
                    wake.clear()
                    try:await asyncio.wait_for(wake.wait(),max(0,wait_until-time.monotonic()))
                    except TimeoutError:pass
                bytes_pending+=len(block);queue.put_nowait((block,received))
                peak_bytes=max(peak_bytes,bytes_pending);peak_messages=max(peak_messages,queue.qsize())
                await asyncio.sleep(0)
        except asyncio.CancelledError:pass
        except BaseException as exc:
            fault.check();fault.observe(exc,'read')
        finally:producer_done=True;wake.set()

    async def mapping():
        nonlocal map_polls
        try:
            while not halting and not stop.is_set() and time.monotonic()<deadline:
                await asyncio.sleep(min(1,max(0,deadline-time.monotonic())))
                if halting or stop.is_set() or deadline-time.monotonic()<=source.limits.stage_s:break
                map_polls+=1
                await source._snapshot(metadata,'during')
        except asyncio.CancelledError:pass
        except _StopRequested:pass
        except BaseException as exc:
            fault.check();fault.observe(exc,'process_map')

    producer=asyncio.create_task(produce());mapper=asyncio.create_task(mapping())
    drain_deadline=None
    try:
        while True:
            fault.check()
            if stop.is_set():manifest.update(status='cancelled',termination_reason='stop_requested');break
            if time.monotonic()>=source._overall_deadline:
                fault.observe(TransportError('timeout','Source overall deadline exceeded'),'overall');break
            if producer_done or time.monotonic()>=deadline or fault.first is not None:
                halting=True
                if drain_deadline is None:drain_deadline=time.monotonic()+source.limits.close_s
                if queue.empty():break
                if time.monotonic()>=drain_deadline:
                    fault.observe(TransportError('timeout','Frame writer drain deadline exceeded'),'drain');break
            try:block,received=queue.get_nowait()
            except asyncio.QueueEmpty:
                await asyncio.sleep(.005);continue
            bytes_pending-=len(block);wake.set()
            if manifest['bytes']+len(block)>source.limits.total_bytes or manifest['chunks']>=source.limits.records:
                fault.observe(TransportError('budget_exceeded','Trace total/record budget exceeded',
                    evidence={'incoming_bytes':len(block),'incoming_block_persisted':False}),'persist_chunk');break
            ref={'seq':manifest['chunks'],'offset':manifest['bytes'],'length':len(block),
                 'sha256':hashlib.sha256(block).hexdigest(),'host_received_monotonic_ns':received}
            source._stage='persist_chunk';io_started=time.monotonic()
            binary.write(block);binary.flush();os_fsync(binary.fileno())
            chunks.write(encode_json(ref));chunks.flush();os_fsync(chunks.fileno())
            manifest['chunks']+=1;manifest['bytes']+=len(block)
            if time.monotonic()-io_started>source.limits.stage_s:
                raise TransportError('timeout','Synchronous frame fsync exceeded stage budget; block retained without consumer ACK')
            source._stage='consumer_ack';before=time.monotonic();ack=emit(dict(ref))
            if inspect.isawaitable(ack):ack=await source._call(ack,'consumer_ack',source.limits.ack_s)
            if time.monotonic()-before>source.limits.ack_s:raise TransportError('timeout','Synchronous frame ACK deadline exceeded')
            if type(ack) is not dict or ack.get('durable') is not True:raise TransportError('emit_failed','Chunk consumer requires durable=True')
            manifest['consumer_acknowledged_chunks']+=1
            await asyncio.sleep(0)
        if fault.exception() is not None:raise fault.exception()
        if manifest['status']=='in_progress':manifest.update(status='complete',termination_reason='duration_limit')
    except BaseException as exc:
        if not isinstance(exc,(asyncio.CancelledError,_StopRequested)):
            fault.check();fault.observe(exc,source._stage)
            raise fault.exception()
        raise
    finally:
        halting=True;producer.cancel();mapper.cancel()
        await asyncio.wait((producer,mapper),timeout=.1)
        for task,name in ((producer,'frame_drain'),(mapper,'frame_mapping')):
            if not task.done():
                source._unsettled.append(name);task.add_done_callback(lambda t:None if t.cancelled() else t.exception())
            elif not task.cancelled():task.exception()
        manifest['capture_end_monotonic_ns']=time.monotonic_ns()
        stats.update(acquired_blocks=acquired,acquired_bytes=acquired_bytes,peak_pending_messages=peak_messages,
                     peak_pending_bytes=peak_bytes,unpersisted_acquired_blocks=max(0,acquired-manifest['chunks']),
                     metadata_poll_attempts=map_polls,secondary_errors=list(fault.secondary),
                     synchronous_storage_scope='Event loop may block during one bounded-size fsync; process owner hard deadline remains final bound')


def os_fsync(fd):
    import os
    os.fsync(fd)
