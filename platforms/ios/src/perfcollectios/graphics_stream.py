"""Explicit Graphics-only controlled route; same owned USB/RSD/DVT entry."""
from datetime import datetime,timezone
import time
from .graphics_source import GraphicsSource
from .stream_evidence import StreamRecorder,compact
from .capacity import BOUNDED_PROFILE
from .transport import RawBatch,TransportError
from .stream_transport import PersistentSysmonTransport,StreamClient
from .stream_protocol import PROTOCOL
from .pmd_api import SDK_VERSION

GRAPHICS_PROFILE="sdk_graphics_controlled"

class GraphicsSession:
    def __init__(self,start,sdk,spool,controls,send,*,stop_exception):
        self.start=start; self.sdk=sdk; self.spool=spool; self.controls=controls; self.send=send
        self.stop_exception=stop_exception; self.recorder=StreamRecorder(BOUNDED_PROFILE,spool)
        self.max_points=start["max_points"]; self.acknowledged=0; self.deadline=None
        self.requested_stop=False; self.limit_reached=False; self.graphics_summary=None; self.end_trigger="point_limit"
        sdk.budget.enable_stream()
    async def run_graphics(self,dvt):
        owner=self
        class Stop:
            def is_set(self): return owner.controls.stop.is_set() or owner.requested_stop or owner.limit_reached
        def evidence(record):
            return {"durable":True,"reference":self.spool.append("graphics_raw_event",record)}
        async def emit(observation):
            seq=self.acknowledged
            projection={"protocol":PROTOCOL,"session_id":self.start["session_id"],"point_seq":seq,
                "device_id":self.start["device_id"],"app_id":self.start["app_id"],"provenance":self.sdk.execution,
                "source_version":self.sdk.source_version,"host_observed_monotonic_ns":observation["host_observed_monotonic_ns"],
                "observation_mode":"metric_update","graphics_observation":observation}
            packet=observation["raw_evidence_ref"]
            reference=self.spool.append("point_projection",{"projection":projection,"packet_ref":packet})
            self.controls.expected=seq
            self.send({"type":"point",**projection,"evidence_ref":{"packet":packet,"projection":reference}})
            stop=await self.sdk.budget.guard(self.controls.ack(seq))
            self.acknowledged+=1; self.sdk.budget.mark_durable_progress()
            self.requested_stop=stop; self.limit_reached=self.acknowledged>=self.max_points
            return {"durable":True}
        source=GraphicsSource(dvt,evidence,factory=self.sdk.graphics_factory,provenance=self.sdk.execution,
            source_version=self.sdk.source_version,max_events=64,max_evidence_bytes=4*1024*1024,
            max_duration_s=self.start["duration_s"],stop_timeout_s=1,stop_event=Stop(),
            delivery_reserve_s=min(.25,self.start["duration_s"]*.1),
            sequence_types=(list,tuple,getattr(self.sdk,"mutable_array_class",list)))
        try:
            async with source: result=await source.run(emit,Stop())
            if self.requested_stop or self.controls.stop.is_set(): raise self.stop_exception()
            if not self.acknowledged: raise TransportError("source_semantics_unknown","Graphics produced no dictionary metric observations; see raw events")
            if self.limit_reached: result={**result,"status":"complete","termination_trigger":"point_limit"}
            self.graphics_summary=result
            return {}
        except TransportError as exc:
            if (exc.code=="timeout" and (exc.evidence or {}).get("termination_category")=="duration_limit"
                and not (exc.evidence or {}).get("graphics_cleanup")):
                if not self.acknowledged: raise TransportError("timeout","No Graphics observations before duration limit",evidence=exc.evidence) from exc
                self.end_trigger="duration_limit"
                self.graphics_summary={**(source.last_summary or {}),"status":"complete","termination_trigger":"duration_limit"}
                return {}
            if exc.code=="evidence_failed":
                raise TransportError("internal_error",str(exc),evidence=exc.evidence) from exc
            raise
        finally:
            if self.graphics_summary is None: self.graphics_summary=source.last_summary

def static_preflight(device_id,app_id,stop,timeout):
    from .environment_check import diagnose_environment
    result=diagnose_environment()
    return {"ok":result["ok"] and not stop.is_set(),"execution":"device_capture",
        "code":"cancelled" if stop.is_set() else (None if result["ok"] else "tool_unavailable"),
        "reason":"Static gate only; Graphics visibility and USB/RSD/DVT checked during capture",
        "graphics_visibility":"not_tested","device_commands":False}

class GraphicsTransport(PersistentSysmonTransport):
    """Default-off explicit profile, not a sysmon/Graphics merge."""
    timeout_defaults={"preflight":30,"first_batch":30,"read":15}
    def __init__(self,evidence_directory,*,max_points=12,duration_s=10,execution="device_capture",command=None,preflight=None,discovery=None):
        if type(max_points) is not int or not 1<=max_points<=16: raise ValueError("Graphics max_points must be 1..16")
        if type(duration_s) not in (int,float) or not 1<=duration_s<=10: raise ValueError("Graphics duration_s must be 1..10")
        super().__init__(evidence_directory,max_points=max_points,duration_s=duration_s,execution=execution,
            command=command,preflight=preflight or (static_preflight if execution=="device_capture" else None),discovery=discovery)
    def describe(self):
        result=super().describe()
        result.update(transport="controlled Graphics-only",capture_profile=GRAPHICS_PROFILE,capture_source="graphics",
            graphics_visibility="not_tested",scope="display",observation_mode="metric_update",
            time_domain="host.monotonic.graphics_observation",gpu_normalized=False,
            real_device_validation="not_tested",
            duration_scope="Graphics enter/start through observation delivery; owned route setup has independent phase deadlines",
            delivery_reserve_s=min(.25,self.duration_s*.1),
            event_capacity_profile=result["sysmon_profile"],
            session_limits={**result["session_limits"],"max_points":16,"max_duration_s":10,
                "graphics_raw_events":64,"graphics_evidence_bytes":4*1024*1024,"graphics_queue_items":8},
            metrics=[{"key":"fps","unit":"fps","scope":"display"}])
        return result
    def create_capture(self,request):
        self.validate_capture_request(request)
        return GraphicsHandle(self,request)

class GraphicsHandle:
    def __init__(self,transport,request):
        self.transport=transport; self.request=request; self.client=None; self.terminal_metadata=None; self.end_reason="source exhausted"
    def read_batch(self,stop,timeout):
        if self.client is None:
            start={"protocol":PROTOCOL,"op":"start","session_id":self.request.session_id,"device_id":self.request.device_id,
                "app_id":self.request.app_id,"max_points":self.request.max_batches,"duration_s":self.transport.duration_s,
                "interval_ms":1000,"evidence_dir":str(self.transport.directory),"capture_source":"graphics"}
            self.client=StreamClient(start,self.transport.command)
        frame=self.client.read_point(stop,timeout)
        if frame is None:
            if self.client.terminal.get("termination_trigger")=="duration_limit": self.end_reason="stream duration limit reached"
            return None
        return self.map_frame(frame)
    def map_frame(self,frame):
        if frame.get("provenance")!=self.transport.execution or (frame.get("device_id"),frame.get("app_id"))!=(self.request.device_id,self.request.app_id):
            raise TransportError("protocol_error","Graphics target context/provenance mismatch")
        if self.transport.execution=="device_capture" and frame.get("source_version")!="pymobiledevice3/"+SDK_VERSION:
            raise TransportError("unsupported_version","Unreviewed Graphics SDK version")
        observation=frame["graphics_observation"]; stamp=frame["host_observed_monotonic_ns"]
        if observation["host_observed_monotonic_ns"]!=stamp or type(stamp) is not int or not 0<=stamp<=time.monotonic_ns():
            raise TransportError("protocol_error","Invalid Graphics observation time")
        target={"device_id":self.request.device_id,"app_id":self.request.app_id,"target_generation":self.request.target_generation,
            "device_id_source":"explicit owned USB binding","device_id_stability":"capture session identity snapshot",
            "process_id":None,"process_instance":{"value":"unknown","reason":"Display source; selected app is context only"},
            "attribution":{"scope":"display","selected_app_context_only":True,"process_attribution":"not_available"}}
        row={"target":target,"observation_mode":"metric_update","metrics":{"fps":observation["metrics"]["fps"]},
            "source_timestamp":{"value":stamp,"unit":"ns","clock_domain":"host.monotonic.graphics_observation"}}
        raw=compact({"provenance":self.transport.execution,"samples":[row],"native_evidence_ref":frame["evidence_ref"],
            "graphics_diagnostics":{"native_time":observation["native_time"],"gpu_candidates":{k:v for k,v in observation["metrics"].items() if k!="fps"}},
            "stream":{"protocol":PROTOCOL,"worker_pid":self.client.process.pid,"point_seq":frame["point_seq"]}}).decode()
        return RawBatch(raw,"pymobiledevice3.graphics.controlled",frame["source_version"],self.transport.execution,
            time.monotonic_ns(),datetime.now(timezone.utc).isoformat())
    def acknowledge_batch(self,ack,stop): self.client.acknowledge(ack,stop)
    def close(self):
        if self.client is not None:
            try: self.client.close()
            finally: self.terminal_metadata=self.client.terminal
