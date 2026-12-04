"""Single-owned-DVT SDK sources; no opener, provider fallback, or retry."""
import asyncio
import time
from . import activity_frame_probe as probe
from .app_sync_diagnostic import BorrowedDvt
from .stream_process_fields import ALL_FIELDS


# A/B reduction preserves current projections and the reviewed instance and
# counter evidence. Optional byte fields are kept when the device advertises them.
_SYSMON_COMPACT_REQUIRED = frozenset({
    'pid', 'uniqueID', 'startAbsTime', 'cpuUsage', 'procAge',
    'cpuTotalUser', 'cpuTotalSystem', 'physFootprint',
})
_SYSMON_COMPACT_FIELDS = _SYSMON_COMPACT_REQUIRED | {'threadCount'} | {name for name, *_ in ALL_FIELDS}


class TapSource:
    def __init__(self,dvt,source,interval_ms=None,*,read_gate_wait_s=None,backpressure_snapshot=None,
                 compact_process_attrs=False):
        self.read_gate_wait_s=read_gate_wait_s;self.backpressure_snapshot=backpressure_snapshot
        self.dvt=dvt;self.source=source;self.interval_ms=interval_ms;self.session=None;self.process_attrs=[];self.schema=None
        self.compact_process_attrs=compact_process_attrs
        self.process_schema_selection=None
    async def start(self):
        self.session=probe._make_sdk_session(BorrowedDvt(self.dvt),probe.Limits(),python_parser=False,
            read_gate_wait_s=self.read_gate_wait_s,backpressure_snapshot=self.backpressure_snapshot)
        if self.source=='sysmon':
            # Control-channel cancellation does not fence a one-way stop on
            # this source channel. Obtain the source's own correlated reply.
            self.session.require_stop_reply=True
            from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
            provider=BorrowedDvt(self.dvt)
            tap=await Sysmontap.create(provider,self.interval_ms)
            self.session.tap=tap
            advertised=list(tap._config['procAttrs'])
            if not {'pid','physFootprint'}<=set(advertised):raise ValueError('Required Sysmon fields unavailable')
            selected=advertised
            selection={'mode':'full','advertised_count':len(advertised)}
            if self.compact_process_attrs:
                missing=_SYSMON_COMPACT_REQUIRED-set(advertised)
                if missing:
                    selection['missing_compact_fields']=sorted(missing)
                else:
                    # Rebuild the *unstarted* tap so its SDK row schema and
                    # device request stay in the same advertised order.
                    selected=[name for name in advertised if name in _SYSMON_COMPACT_FIELDS]
                    tap=Sysmontap(provider,selected,list(tap._config['sysAttrs']),interval_ms=self.interval_ms)
                    selection['mode']='compact'
            tap._config['ur']=self.interval_ms
            self.session.tap=tap
            self.process_attrs=selected
            self.process_schema_selection={**selection,'selected_count':len(selected)}
        self.schema={'tap_config':self.session.tap._config,'process_attributes':self.process_attrs,
            'read_gate_wait_s':self.session.read_gate_wait_s,'read_gate_clock':'host.perf_counter'}
        await self.session.prepare()
        queue=self.session.service.messages;put=queue.put
        async def stamped_put(item):
            if isinstance(item,tuple) and len(item)==2:item=(*item,time.perf_counter_ns())
            return await put(item)
        queue.put=stamped_put
        await self.session.start()
    async def read(self):return await self.session.read()
    async def stop_receiving(self):
        if self.session is not None:await self.session.stop_receiving()
    def pending(self):return self.session is not None and self.session.has_stop_tail_pending()
    def cleanup(self):
        if self.session is None:return None
        self.session.cleanup_observers()
        return {'integrity':self.session.stop_integrity,'source_error':self.session.source_error,
            'events':list(self.session.stop_trace),'events_omitted':self.session.stop_trace_omitted}


class ServiceSource:
    def __init__(self,dvt,source,pid,interval_ms,*,preserve_network_cadence=False):
        self.dvt=dvt;self.source=source;self.pid=pid;self.interval_ms=interval_ms;self.service=None
        self.preserve_network_cadence=preserve_network_cadence
        self.network_next_due=None
        self.closing=False;self.closed=False;self.first=True;self.read_busy=False;self.process_attrs=[]
        self.stop_signal=asyncio.Event();self.rpc_done=asyncio.Event();self.rpc_done.set()
        self.rpc_started=self.rpc_completed=self.responses_returned=self.rpc_cancelled=0
        self.read_phase='idle';self.stopped_before_rpc=0;self.cancel_reply_observed=False
    async def start(self):
        from pymobiledevice3.dtx.channel import DTXChannel
        from pymobiledevice3.dtx import DTXQueue
        if self.source=='graphics':
            from pymobiledevice3.services.dvt.instruments.graphics import Graphics
            self.service=Graphics(BorrowedDvt(self.dvt))
        else:
            from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatistics
            self.service=NetworkStatistics(BorrowedDvt(self.dvt),[self.pid],interval_ms=self.interval_ms)
        with probe._serial_channel_dispatch(DTXChannel,2):await self.service.connect()
        if self.source=='graphics':
            self.service.service.events=DTXQueue(maxsize=2)
            queue=self.service.service.events;put=queue.put
            async def stamped_put(payload):return await put(('continuous_observed_payload',payload,time.perf_counter_ns()))
            queue.put=stamped_put
            await self.service.service.start_sampling_at_time_interval_(self.interval_ms/1000)
        else:await self.service.service.start_sampling_for_pids_([self.pid])
    async def read(self):
        if self.source=='graphics':
            _,payload,observed=await self.service.service.events.get()
            return 'plist',payload,observed
        if not self.first and not self.closing:
            self.read_phase='interval_wait'
            delay=self.interval_ms/1000
            if self.network_next_due is not None:
                delay=max(0,self.network_next_due-asyncio.get_running_loop().time())
            try:await asyncio.wait_for(self.stop_signal.wait(),delay)
            except TimeoutError:pass
        self.first=False
        if self.closing:
            self.read_phase='stopped_before_rpc';self.stopped_before_rpc+=1
            raise EOFError('Network sampling stopped before next RPC')
        self.read_busy=True;self.rpc_done.clear();self.rpc_started+=1;self.read_phase='rpc_inflight'
        try:
            # Preserve NSDate and empty replies; _sample_once() mutates dates
            # and the SDK public iterator discards warmup/empty responses.
            payload=await self.service.service.sample_attributes_for_pids_({},[self.pid])
            self.rpc_completed+=1;self.responses_returned+=1;self.read_phase='response_returned'
            if self.preserve_network_cadence:
                self.network_next_due=asyncio.get_running_loop().time()+self.interval_ms/1000
            return 'plist',payload
        except asyncio.CancelledError:
            self.rpc_cancelled+=1;self.read_phase='rpc_cancelled';raise
        except Exception:self.read_phase='rpc_failed';raise
        finally:self.read_busy=False;self.rpc_done.set()
    def pending(self):
        return bool(self.service is not None and self.source=='graphics' and self.service.service.events.qsize())
    async def stop_receiving(self):
        if self.closed:return
        self.closing=True;self.stop_signal.set()
        if self.service is None:self.closed=True;return
        await self.rpc_done.wait()
        if self.source=='graphics':await self.service.service.stop_sampling()
        else:await self.service.service.stop_sampling_for_pids_([self.pid])
        channel=self.service.service._channel;connection=channel._connection
        from pymobiledevice3.dtx import PInt32
        if not channel._closed:
            await connection._control_svc.cancel_channel(PInt32(channel.code))
            self.cancel_reply_observed=True
            while (channel._queue.qsize() or getattr(channel,'_probe_dispatch_active',False) or
                   any(not task.done() for task in getattr(channel,'_pending_tasks',())) or self.pending()):await asyncio.sleep(.001)
            connection._services.pop(channel.code,None);connection._channels.pop(channel.code,None)
            channel._shutdown('continuous service cancel reply; queues drained')
        await self.service.close();self.closed=True
    def cleanup(self):
        result={'closed':self.closed,'source_error':None,'cancel_reply_observed':self.cancel_reply_observed}
        if self.service is not None:
            try:
                service=self.service.service;channel=service._channel
                queue=service.events if self.source=='graphics' else None
                result['queues']={'channel_closed':channel._closed,'channel_qsize':channel._queue.qsize(),
                    'channel_actual_maxsize':channel._queue.maxsize,
                    'payload_pending':sum(item is not getattr(queue,'_SHUTDOWN_SENTINEL',None) for item in queue._queue) if queue is not None else 0,
                    'serial_handler_active':bool(getattr(channel,'_probe_dispatch_active',False))}
            except RuntimeError:result['queues']=None
        if self.source=='network':
            result['network_read']={'phase':self.read_phase,'RPC_started':self.rpc_started,'RPC_completed':self.rpc_completed,
                'responses_returned':self.responses_returned,'RPC_cancelled':self.rpc_cancelled,
                'RPC_inflight':self.read_busy,'stopped_before_RPC':self.stopped_before_rpc}
        return result
