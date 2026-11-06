"""Finite Sysmontap + Graphics experiment over one caller-owned DVT provider."""
import asyncio
import json
import time
from .stream_worker import Session
from .graphics_source import GraphicsSource
from .graphics_stream import GraphicsHandle,static_preflight
from .stream_transport import PersistentSysmonTransport,_StreamHandle,StreamClient
from .stream_protocol import PROTOCOL,COMBINED_PROFILE
from .transport import RawBatch,TransportError

class CombinedPointLimit(Exception):
    combined_point_limit=True

class CombinedSession(Session):
    def __init__(self,*args,stop_exception,**kwargs):
        super().__init__(*args,**kwargs)
        self.stop_exception=stop_exception
        self.queue=asyncio.Queue(maxsize=2)
        self.failed=asyncio.Event(); self.error=None
        self.closing=False; self.limit_reached=False
        self.tasks=[]; self.source=None; self.hard_deadline=None
        self.counts={"sysmon":0,"graphics":0}; self.submitted={"sysmon":0,"graphics":0}
        self.valid_fps=0; self.queue_peak=0; self.source_cleanup_error=None
        self.max_source_points={"sysmon":64,"graphics":48}
        self.spool.source_limits={"sysmon_raw":48*1024*1024,"graphics_raw":4*1024*1024,"projections":8*1024*1024}
        self.spool.source_kinds={"native_record":"sysmon_raw","rejected_native_record":"sysmon_raw",
            "graphics_raw_event":"graphics_raw","point_projection":"projections"}
    def start_acquisition(self):
        self.hard_deadline=time.monotonic()+self.start["duration_s"]
        self.deadline=self.hard_deadline-.5  # ACK retains its existing .5s bound
    async def start_sources(self,dvt):
        self.tasks=[asyncio.create_task(self._writer()),asyncio.create_task(self._graphics(dvt))]
        for task in self.tasks:
            task.add_done_callback(lambda value: self._fail(value.exception()) if not value.cancelled() and value.exception() is not None else None)
    def _fail(self,exc):
        if self.error is None: self.error=exc; self.failed.set()
    def is_set(self):
        return self.closing or self.limit_reached or self.controls.stop.is_set()
    async def guard_source(self,awaitable):
        pending=asyncio.ensure_future(awaitable); watcher=asyncio.create_task(self.failed.wait())
        try:
            done,_=await asyncio.wait((pending,watcher),return_when=asyncio.FIRST_COMPLETED)
            if self.failed.is_set(): raise self.error
            return pending.result()
        finally:
            for task in (pending,watcher):
                if not task.done(): task.cancel()
            await asyncio.wait((pending,watcher),timeout=.05)
            for task in (pending,watcher):
                if task.done() and not task.cancelled(): task.exception()
                elif not task.done(): task.add_done_callback(lambda value: None if value.cancelled() else value.exception())
    async def _submit(self,source,projection,packet_ref):
        if self.is_set() or self.failed.is_set(): raise asyncio.CancelledError()
        if self.submitted[source]>=self.max_source_points[source]:
            raise TransportError("budget_exceeded",source+" observation budget exhausted",
                evidence={"termination_category":"source_observation_budget","source":source,"limit":self.max_source_points[source],"submitted":self.submitted[source]})
        future=asyncio.get_running_loop().create_future()
        seq=self.submitted[source]
        item=(source,seq,projection,packet_ref,future)
        try:
            await asyncio.wait_for(self.queue.put(item),timeout=.25)
        except TimeoutError as exc:
            raise TransportError("budget_exceeded","Combined output queue backpressure deadline exceeded") from exc
        self.submitted[source]+=1; self.queue_peak=max(self.queue_peak,self.queue.qsize())
        try: return await future
        finally:
            if not future.done(): future.cancel()
    async def publish(self,readiness,pid,attrs,native,stamp):
        item=self.build_projection(readiness,pid,attrs,native,stamp)
        if item is None: return False
        projection,packet_ref=item
        await self.guard_source(self._submit("sysmon",projection,packet_ref))
        return True
    async def _writer(self):
        try:
            while True:
                source,source_seq,projection,packet,future=await self.queue.get()
                if future.cancelled() or self.closing or self.limit_reached: continue
                seq=self.acknowledged
                projection={**projection,"point_seq":seq,"observation_source":source,
                    "source_observation_seq":source_seq,"observation_mode":"metric_update",
                    "writer_delivery_monotonic_ns":time.monotonic_ns()}
                ref=self.spool.append("point_projection",{"projection":projection,"packet_ref":packet})
                if self.controls.bad.is_set() or not self.controls.queue.empty():
                    raise TransportError("protocol_error","Unsolicited combined control before point")
                self.controls.expected=seq
                self.send({"type":"point",**projection,"evidence_ref":{"packet":packet,"projection":ref}})
                stop=await self.sdk.budget.guard(self.controls.ack(seq))
                self.acknowledged+=1; self.counts[source]+=1; self.sdk.budget.mark_durable_progress()
                if hasattr(self,"confirmed_observation"): self.confirmed_observation(source,projection)
                if source=="graphics" and projection["graphics_observation"]["metrics"]["fps"]["value"] is not None: self.valid_fps+=1
                if not future.done(): future.set_result({"durable":True})
                if stop: raise self.stop_exception()
                if self.acknowledged>=self.max_points:
                    self.limit_reached=True; raise CombinedPointLimit()
        except asyncio.CancelledError: raise
        except BaseException as exc:
            self._fail(exc)
    async def _graphics(self,dvt):
        def evidence(record):
            return {"durable":True,"reference":self.spool.append("graphics_raw_event",record)}
        async def emit(observation):
            projection={"protocol":PROTOCOL,"session_id":self.start["session_id"],
                "device_id":self.start["device_id"],"app_id":self.start["app_id"],"provenance":self.sdk.execution,
                "source_version":self.sdk.source_version,"host_observed_monotonic_ns":observation["host_observed_monotonic_ns"],
                "graphics_observation":observation}
            return await self._submit("graphics",projection,observation["raw_evidence_ref"])
        source=self.source=GraphicsSource(dvt,evidence,factory=self.sdk.graphics_factory,provenance=self.sdk.execution,
            source_version=self.sdk.source_version,max_events=64,max_evidence_bytes=4*1024*1024,
            max_duration_s=max(.01,self.hard_deadline-time.monotonic()),delivery_reserve_s=.5,
            stop_timeout_s=1,stop_event=self,sequence_types=(list,tuple,getattr(self.sdk,"mutable_array_class",list)))
        try:
            try: await asyncio.wait_for(source.__aenter__(),timeout=min(5,max(.01,self.deadline-time.monotonic())))
            except TimeoutError as exc:
                raise TransportError("timeout","Combined Graphics enter exceeded phase deadline",evidence={"stage":"graphics_enter"}) from exc
            try:
                result=await source.run(emit,self)
                if not self.is_set(): raise TransportError("budget_exceeded","Graphics raw event budget exhausted before combined window")
            finally:
                import sys
                await source.__aexit__(*sys.exc_info())
        except asyncio.CancelledError as exc:
            if getattr(exc,"graphics_cleanup_evidence",None): self.source_cleanup_error=exc.graphics_cleanup_evidence
            raise
        except BaseException as exc:
            if (isinstance(exc,TransportError) and exc.code=="timeout" and (exc.evidence or {}).get("termination_category")=="duration_limit"
                and not (exc.evidence or {}).get("graphics_cleanup")):
                if source.last_summary is not None: source.last_summary.update(status="complete",termination_trigger="duration_limit")
                return
            if self.closing: self.source_cleanup_error=getattr(exc,"evidence",None) or {"error_type":type(exc).__name__}
            else: self._fail(exc)
    def required_failure(self):
        if not self.counts["sysmon"] or self.counts["graphics"]<2 or not self.valid_fps:
            return "Combined required sources lack confirmed process or post-warmup FPS observations"
        return None
    async def close_sources(self,primary):
        self.closing=True
        if not self.tasks: return
        # No new frame after stop; allow only the existing in-flight ACK to settle.
        writer,graphics=self.tasks
        # Stop event first: cancellation here can interrupt an iterator that is
        # already closing on the shared duration boundary and manufacture a
        # cleanup failure. Hard cancellation is only the bounded fallback.
        _,pending=await asyncio.wait((graphics,),timeout=2.2)
        if pending:
            graphics.cancel()
            await asyncio.wait((graphics,),timeout=.1)
        if not writer.done():
            await asyncio.wait((writer,),timeout=.55)
            if not writer.done(): writer.cancel()
        _,remaining=await asyncio.wait(self.tasks,timeout=.1)
        for task in self.tasks:
            if task.done() and not task.cancelled(): task.exception()
            elif not task.done(): task.add_done_callback(lambda value: None if value.cancelled() else value.exception())
        while not self.queue.empty():
            future=self.queue.get_nowait()[-1]
            if not future.done(): future.cancel()
        if pending or remaining or self.source_cleanup_error:
            raise TransportError("cleanup_failed","Combined source cleanup failed or tasks unsettled",
                evidence={"graphics_cleanup":self.source_cleanup_error,"unsettled_tasks":len(remaining)})
    def combined_summary(self):
        return {"profile":COMBINED_PROFILE,"confirmed_by_source":dict(self.counts),"submitted_by_source":dict(self.submitted),
            "valid_fps_observations":self.valid_fps,"output_queue_limit":2,"output_queue_peak":self.queue_peak,
            "per_source_point_limits":self.max_source_points,"graphics":self.source.last_summary if self.source else None,
            "source_evidence_limits":self.spool.source_limits,"source_evidence_bytes":self.spool.source_bytes,
            "acquisition_deadline_monotonic_s":self.hard_deadline,"read_deadline_monotonic_s":self.deadline,
            "failure_policy":"Any required source failure ends both; previously durable points preserved",
            "native_source_types":{"sysmon":"native_record/sdk_packet","graphics":"graphics_raw_event"}}

def combined_preflight(device_id,app_id,stop,timeout):
    result=static_preflight(device_id,app_id,stop,timeout)
    result.update(reason="Static environment only; owned capture worker validates target, schema and both sources",
        sysmon_visibility="not_tested",target_permissions="not_tested",device_commands=False)
    return result

class CombinedTransport(PersistentSysmonTransport):
    independent_source_clocks=frozenset(("sysmon","graphics"))
    timeout_defaults={"preflight":30,"first_batch":30,"read":12}
    def __init__(self,evidence_directory,*,max_points=None,duration_s=None,execution="device_capture",command=None,preflight=None,discovery=None,include_gpu=False,include_network=False,network_window_s=15):
        if type(include_gpu) is not bool: raise ValueError("include_gpu must be bool")
        if type(include_network) is not bool: raise ValueError("include_network must be bool")
        if type(network_window_s) is not int or network_window_s not in (15,30): raise ValueError("network_window_s must explicitly be 15 or 30")
        if network_window_s==30 and not include_network: raise ValueError("30s network window requires include_network=True")
        self.network_window_s=network_window_s
        self.include_network=include_network
        point_limit=112 if include_network and network_window_s==30 else 72
        if max_points is None: max_points=point_limit if include_network else 96
        if duration_s is None: duration_s=network_window_s if include_network else 30
        if include_network:
            if type(max_points) is not int or not 9<=max_points<=point_limit: raise ValueError("Network combined points exceed chosen profile limit")
            if type(duration_s) not in (int,float) or not 1<=duration_s<=network_window_s: raise ValueError("Network combined duration exceeds chosen profile window")
            self.independent_source_clocks=frozenset(("sysmon","graphics","network"))
        self.include_gpu=include_gpu
        if type(max_points) is not int or not 6<=max_points<=(point_limit if include_network else 96): raise ValueError("Combined max_points exceeds profile event limit")
        if type(duration_s) not in (int,float) or not 1<=duration_s<=30: raise ValueError("Combined duration must be 1..30 seconds")
        super().__init__(evidence_directory,max_points=max_points,duration_s=duration_s,execution=execution,
            command=command,preflight=preflight or (combined_preflight if execution=="device_capture" else None),
            discovery=discovery,include_cpu=True,include_process_memory=True,include_process_io=True)
    def describe(self):
        result=super().describe()
        result.update(transport="experimental combined Sysmontap and Graphics",capture_profile=COMBINED_PROFILE,
            event_capacity_profile=COMBINED_PROFILE,capture_source="combined",real_device_validation="not_tested",
            observation_mode="metric_update",independent_observation_sources=["sysmon","graphics"],
            duration_scope="30s shared acquisition window after Sysmontap start; independent setup/cleanup deadlines",
            source_failure_policy="Any required source fails entire session; retain durable points",
            preflight_policy="Static environment only; target, schemas and both source visibility checked in the single owned capture worker",
            delivery_reserve_s=.5,output_queue_limit=2,per_source_point_limits={"sysmon":64,"graphics":48},
            source_evidence_limits={"sysmon_raw":48*1024*1024,"graphics_raw":4*1024*1024,"projections":8*1024*1024},
            gpu_normalized=self.include_gpu,include_gpu=self.include_gpu,
            gpu_semantics="source_defined_unverified; historical Apple definitions, current iOS26 driver/window uncalibrated" if self.include_gpu else "raw_candidates_only",
            network_source="not_integrated",
            session_limits={**result["session_limits"],"max_points":96,"max_duration_s":30,"graphics_evidence_bytes":4*1024*1024},
            metrics=result["metrics"]+[{"key":"fps","unit":"fps","scope":"display"}]+([
                {"key":key,"unit":"%","scope":"device","scale":"percent_0_100"}
                for key in ("gpu.device_utilization","gpu.renderer_utilization","gpu.tiler_utilization")] if self.include_gpu else []))
        if self.include_network:
            from .network_combined import network_description
            result=network_description(result,self.network_window_s)
        return result
    def create_capture(self,request):
        self.validate_capture_request(request)
        if request.max_batches<(9 if self.include_network else 6): raise ValueError("Combined request has insufficient event capacity")
        return CombinedHandle(self,request)

class CombinedHandle:
    def __init__(self,transport,request):
        self.transport=transport; self.request=request; self.client=None; self.end_reason="source exhausted"; self.terminal_metadata=None
        self.sysmon=_StreamHandle(transport,request); self.graphics=GraphicsHandle(transport,request)
        self.sequences={source:0 for source in transport.independent_source_clocks}
    def read_batch(self,stop,timeout):
        if self.client is None:
            start={"protocol":PROTOCOL,"op":"start","session_id":self.request.session_id,"device_id":self.request.device_id,
                "app_id":self.request.app_id,"max_points":self.request.max_batches,"duration_s":self.transport.duration_s,
                "interval_ms":self.transport.interval_ms,"evidence_dir":str(self.transport.directory),
                "capture_source":("combined_network_30s" if self.transport.network_window_s==30 else "combined_network") if self.transport.include_network else "combined"}
            self.client=StreamClient(start,self.transport.command)
            self.sysmon.client=self.graphics.client=self.client
        frame=self.client.read_point(stop,timeout)
        if frame is None:
            self.end_reason="stream duration limit reached" if self.client.terminal.get("termination_trigger")=="duration_limit" else "source exhausted"
            return None
        return self.map_frame(frame)
    def map_frame(self,frame):
        source=frame.get("observation_source")
        if source not in self.sequences or type(frame.get("source_observation_seq")) is not int or frame.get("source_observation_seq")!=self.sequences[source]:
            raise TransportError("protocol_error","Unordered combined source observation")
        self.sequences[source]+=1
        if source=="network":
            from .network_combined import network_batch
            raw=network_batch(self,frame)
        else: raw=(self.sysmon if source=="sysmon" else self.graphics).map_frame(frame)
        data=json.loads(raw.raw)
        if source=="graphics" and self.transport.include_gpu:
            from .graphics_gpu import utilization_metrics
            data["samples"][0]["metrics"].update(utilization_metrics(data["graphics_diagnostics"]["gpu_candidates"],
                synthetic=self.transport.execution=="synthetic",source_version=frame["source_version"]))
        data["samples"][0].update(observation_mode="metric_update",observation_source=source,
            source_observation_seq=frame["source_observation_seq"])
        data["stream"]["observation_source"]=source
        data["stream"]["source_observation_seq"]=frame["source_observation_seq"]
        data["stream"]["writer_delivery_monotonic_ns"]=frame["writer_delivery_monotonic_ns"]
        # Source clocks are retained, never sorted or rewritten to match arrival.
        return RawBatch(json.dumps(data,ensure_ascii=False,separators=(",",":")),raw.source,raw.source_version,
            raw.provenance,raw.host_received_monotonic_ns,raw.host_received_utc)
    def acknowledge_batch(self,ack,stop): self.client.acknowledge(ack,stop)
    def close(self):
        if self.client is not None:
            try: self.client.close()
            finally: self.terminal_metadata=self.client.terminal
