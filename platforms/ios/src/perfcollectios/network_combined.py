"""Opt-in 15s network extension; reuse NetworkSource and the existing ACK owner."""
import asyncio
from datetime import datetime,timezone
import json
import time
from .combined_stream import CombinedSession
from .network_source import NetworkSource,COUNTER_FIELDS
from .stream_protocol import PROTOCOL,NETWORK_COMBINED_PROFILE,NETWORK_30_PROFILE
from .transport import TransportError,RawBatch
from .pmd_api import SDK_VERSION

def network_policy(window=15):
    if window==30:
        return {"profile":NETWORK_30_PROFILE,"window_s":30,"max_points":112,
            "point_limits":{"sysmon":40,"graphics":40,"network":40},
            "source_bytes":{"sysmon_raw":32*1024*1024,"graphics_raw":4*1024*1024,"network_raw":8*1024*1024,"projections":12*1024*1024},
            "network_observations":40,"network_events":96,"network_evidence_bytes":8*1024*1024}
    if window!=15: raise ValueError("Unsupported explicit network window")
    return {"profile":NETWORK_COMBINED_PROFILE,"window_s":15,"max_points":72,
        "point_limits":{"sysmon":32,"graphics":24,"network":32},
        "source_bytes":{"sysmon_raw":24*1024*1024,"graphics_raw":4*1024*1024,"network_raw":4*1024*1024,"projections":8*1024*1024},
        "network_observations":32,"network_events":64,"network_evidence_bytes":4*1024*1024}

class NetworkCombinedSession(CombinedSession):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.counts["network"]=self.submitted["network"]=0
        self.policy=network_policy(30 if self.start.get("capture_source")=="combined_network_30s" else 15)
        self.max_source_points=self.policy["point_limits"]
        self.spool.source_limits=dict(self.policy["source_bytes"])
        self.spool.source_kinds["network_raw_event"]="network_raw"
        self.network_source=None; self.network_task=None; self.network_cleanup_error=None
        self.identity_ready=asyncio.Event(); self.network_identity=None
        self.bound_pid=None; self.recheck_pid=None
        self.network_valid={key:0 for _,key in COUNTER_FIELDS}
        self.counter_reset_notes=[]; self.counter_resets=0
    def bind_network_target(self,pid,readiness,recheck):
        if type(pid) is not int or pid<=0: raise TransportError("target_disappeared","Network requires a bound process PID")
        self.bound_pid=pid; self.recheck_pid=recheck
    async def start_sources(self,dvt):
        await super().start_sources(dvt)
        self.network_task=asyncio.create_task(self._network(dvt))
        self.network_task.add_done_callback(lambda task:self._fail(task.exception()) if not task.cancelled() and task.exception() is not None else None)
    async def publish(self,*args):
        published=await super().publish(*args)
        if published and not self.identity_ready.is_set():
            instance=self.identity[1] if self.identity else None
            if self.policy["window_s"]==30 and (instance is None or (type(instance[1]) is str and not instance[1])):
                error=TransportError("source_semantics_unknown","Network30 requires a known native process instance; PID alone is insufficient")
                self._fail(error)
                raise error
            self.network_identity=self.identity
            self.identity_ready.set()
        return published
    def confirmed_observation(self,source,projection):
        if source=="network":
            for key,metric in projection["network_observation"]["metrics"].items():
                if key in self.network_valid and type(metric.get("value")) is int and metric["value"]>=0:
                    self.network_valid[key]+=1
                if self.policy["window_s"]==30 and metric.get("continuity")=="reset":
                    self.counter_resets+=1
                    if len(self.counter_reset_notes)<8:
                        self.counter_reset_notes.append({"source_observation_seq":projection["source_observation_seq"],
                            "key":key,"previous_value":metric.get("previous_value"),"value":metric.get("value"),
                            "action":"Raw counter retained with reset marker; no cross-reset rate or PID rebind"})
    async def _network(self,dvt):
        try:
            # Network never learns a PID from a display event. Require the first
            # checked Sysmontap process instance to have a durable receipt.
            waiting_until=min(self.deadline,time.monotonic()+5)
            while not self.identity_ready.is_set():
                if self.is_set(): return
                if time.monotonic()>=waiting_until:
                    raise TransportError("timeout","Network target instance was not confirmed within startup stage")
                await asyncio.sleep(.01)
            def evidence(record):
                return {"durable":True,"reference":self.spool.append("network_raw_event",record)}
            async def emit(observation):
                # The coordinator owns the first error/stop sentinel. Peers
                # cancel instead of wrapping that sentinel as emit_failed.
                if self.is_set() or self.failed.is_set(): raise asyncio.CancelledError()
                if await self.recheck_pid()!=self.bound_pid or self.identity!=self.network_identity:
                    raise TransportError("target_disappeared","Network target binding/instance changed; new session required")
                if observation["pid"]!=self.bound_pid:
                    raise TransportError("protocol_error","Network source PID disagrees with bound process")
                # Full native_record is in the complete response sidecar. Avoid
                # copying it into small IPC frames; metrics/time/deltas remain.
                compact={k:v for k,v in observation.items() if k!="native_record"}
                projection={"protocol":PROTOCOL,"session_id":self.start["session_id"],
                    "device_id":self.start["device_id"],"app_id":self.start["app_id"],"pid":self.bound_pid,
                    "instance":self.network_identity[1],"provenance":self.sdk.execution,
                    "source_version":self.sdk.source_version,"host_observed_monotonic_ns":observation["host_observed_monotonic_ns"],
                    "network_observation":compact}
                return await self._submit("network",projection,observation["raw_evidence_ref"])
            source=self.network_source=NetworkSource(dvt,self.bound_pid,
                {"device_id":self.start["device_id"],"bundle_id":self.start["app_id"],"session_id":self.start["session_id"]},evidence,
                factory=getattr(self.sdk,"network_factory",None),provenance=self.sdk.execution,source_version=self.sdk.source_version,
                max_duration_s=max(.01,self.hard_deadline-time.monotonic()),max_observations=self.policy["network_observations"],max_events=self.policy["network_events"],
                interval_ms=1000,max_event_bytes=256*1024,max_evidence_bytes=self.policy["network_evidence_bytes"],stage_timeout_s=5,
                stop_timeout_s=.5,stop_event=self,sequence_types=(list,tuple,getattr(self.sdk,"mutable_array_class",list)))
            async with source:
                await source.run(emit,self)
            if not self.is_set(): raise TransportError("budget_exceeded","Network source observation budget ended before shared window",
                evidence={"termination_category":"source_observation_budget","source":"network","limit":self.policy["network_observations"]})
            if any(record.get("status")=="failed" for record in source.cleanup):
                raise TransportError("cleanup_failed","Network source cleanup reported a failure",evidence={"cleanup":source.cleanup})
        except asyncio.CancelledError as exc:
            self.network_cleanup_error=getattr(exc,"network_cleanup_evidence",None)
            raise
        except BaseException as exc:
            if self.network_source is not None and any(record.get("status")=="failed" for record in self.network_source.cleanup):
                self.network_cleanup_error={"cleanup":list(self.network_source.cleanup)}
            if self.closing: self.network_cleanup_error=getattr(exc,"evidence",None) or {"error_type":type(exc).__name__}
            else: self._fail(exc)
    def required_failure(self):
        prior=super().required_failure()
        if prior: return prior
        if not self.counts["network"] or not all(self.network_valid.values()):
            return "Network required source lacks confirmed exact-PID cumulative rx/tx byte observations"
        return None
    async def close_sources(self,primary):
        self.closing=True
        base=asyncio.create_task(super().close_sources(primary))
        tasks=[base]+([self.network_task] if self.network_task is not None else [])
        _,pending=await asyncio.wait(tasks,timeout=3.1)
        for task in pending: task.cancel()
        if pending: await asyncio.wait(pending,timeout=.1)
        errors=[]
        for task in tasks:
            if not task.done():
                task.add_done_callback(lambda done:None if done.cancelled() else done.exception())
            elif not task.cancelled() and task.exception() is not None: errors.append(type(task.exception()).__name__)
        if pending or errors or self.network_cleanup_error:
            raise TransportError("cleanup_failed","Network combined cleanup failed or tasks unsettled",
                evidence={"network_cleanup":self.network_cleanup_error,"other_cleanup_errors":errors,"unsettled_tasks":len(pending)})
    def combined_summary(self):
        result=super().combined_summary()
        result.update(profile=self.policy["profile"],include_network=True,network_valid_fields=self.network_valid,
            network=self.network_source.last_summary if self.network_source else None,
            network_bound_identity=self.network_identity,network_start_gate="First durable Sysmontap instance plus bundle recheck per network observation")
        result["native_source_types"]["network"]="network_raw_event (complete response, including stale warmup and other PIDs)"
        if self.policy["window_s"]==30:
            result.update(network_counter_reset_count=self.counter_resets,network_counter_reset_notes=self.counter_reset_notes,
                counter_reset_notes_omitted=max(0,self.counter_resets-len(self.counter_reset_notes)),
                reference_budget={"sample_slots":224,"non_sample_reserve":32,"global_limit":256})
        return result

def network_description(result,window=15):
    policy=network_policy(window)
    result.update(capture_profile=policy["profile"],event_capacity_profile=policy["profile"],
        capture_source="combined_network_30s" if window==30 else "combined_network",include_network=True,network_source="experimental_not_tested",
        independent_observation_sources=["sysmon","graphics","network"],
        duration_scope=str(window)+"s shared acquisition after Sysmontap start; network begins after first durable bound instance",
        per_source_point_limits=policy["point_limits"],source_evidence_limits=policy["source_bytes"],
        network_limits={"max_raw_events":policy["network_events"],"max_observations":policy["network_observations"],"max_event_bytes":256*1024,
            "max_evidence_bytes":policy["network_evidence_bytes"],"stage_timeout_s":5,"stop_timeout_s":.5,"interval_ms":1000},
        session_limits={**result["session_limits"],"max_points":policy["max_points"],"max_duration_s":window})
    if window==30:
        result.update(network_window_s=30,non_sample_event_reserve=4,minimum_receiver_event_budget=116,
            reference_budget={"sample_slots":224,"non_sample_reserve":32,"global_limit":256},
            native_instance_required=True,worker_close_grace_s=10)
    result["metrics"] += [{"key":key,"unit":"bytes","scope":"process","statistic":"cumulative_counter"} for _,key in COUNTER_FIELDS]
    return result

def network_batch(handle,frame):
    transport=handle.transport; request=handle.request
    if frame.get("provenance")!=transport.execution or (frame.get("device_id"),frame.get("app_id"))!=(request.device_id,request.app_id):
        raise TransportError("protocol_error","Network target context/provenance mismatch")
    if transport.execution=="device_capture" and frame.get("source_version")!="pymobiledevice3/"+SDK_VERSION:
        raise TransportError("unsupported_version","Unreviewed network SDK version")
    pid=frame.get("pid"); observation=frame.get("network_observation",{}); stamp=frame.get("host_observed_monotonic_ns")
    if (type(pid) is not int or pid<=0 or observation.get("pid")!=pid or type(stamp) is not int or not 0<=stamp<=time.monotonic_ns()
        or observation.get("host_observed_monotonic_ns")!=stamp or observation.get("identity_status")!="mapping_key_and_record_pid_match"
        or handle.sysmon.identity!=(pid,frame.get("instance"))):
        raise TransportError("protocol_error","Network identity/observation time is not bound to the checked Sysmontap instance")
    from .target_capabilities import attribution
    instance=frame.get("instance")
    target={"device_id":request.device_id,"app_id":request.app_id,"target_generation":request.target_generation,
        "device_id_source":"same owned USB binding","device_id_stability":"session snapshot; bundle rechecked per network observation",
        "process_id":pid,"process_instance":{"value":str(instance)} if instance else {"value":"unknown","reason":"No native instance identifier"},
        "attribution":attribution(request.app_id),"observation_policy":"sysmon_observe"}
    row={"target":target,"metrics":observation["metrics"],"observation_mode":"metric_update",
        "source_timestamp":{"value":stamp,"unit":"ns","clock_domain":"host.monotonic.network_observation"}}
    data={"provenance":transport.execution,"samples":[row],"native_evidence_ref":frame["evidence_ref"],
        "network_diagnostics":{"native_time":observation["native_time"],"source_deltas":observation["source_deltas"],
            "identity_status":observation["identity_status"],"cumulative_counters_only":True},
        "stream":{"protocol":PROTOCOL,"worker_pid":handle.client.process.pid,"point_seq":frame["point_seq"]}}
    return RawBatch(json.dumps(data,ensure_ascii=False,separators=(",",":")),"pymobiledevice3.network_statistics.combined",
        frame["source_version"],transport.execution,time.monotonic_ns(),datetime.now(timezone.utc).isoformat())
