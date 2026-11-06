"""One worker/tunnel/tap, point frames with durable ACK and bounded sidecar."""
import asyncio
import contextlib
import json
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
from .capacity import BOUNDED_PROFILE
from .dvt_api import PmdDvtSDK, perform_dvt_operation
from .pmd_api import classify_error
from .stream_evidence import EvidenceSpool, StreamRecorder
from .stream_protocol import PROTOCOL, CONTROL_BYTES, ACK_TIMEOUT_S, validate_start, frame_bytes
from .transport import TransportError
from .stream_cpu import cpu_observation
from .stream_process_fields import process_observation

class StreamStopped(Exception): pass

def read_control_line(pipe,limit):
    """No buffered prefetch: a coalesced start+stop must remain visible."""
    raw=bytearray()
    while len(raw)<=limit:
        part=os.read(pipe.fileno(),1)
        if not part: break
        raw.extend(part)
        if part==b"\n": break
    return bytes(raw)

class Controls:
    def __init__(self,pipe):
        self.queue=queue.Queue(maxsize=1); self.stop=threading.Event(); self.bad=threading.Event()
        self.expected=None
        def read():
            try:
                while True:
                    # A daemon blocked in BufferedReader.readline holds its lock
                    # through interpreter finalization (fatal _enter_buffered_busy).
                    # Read the descriptor directly; never hold a Python IO lock.
                    raw=read_control_line(pipe,CONTROL_BYTES)
                    if not raw: self.stop.set(); return
                    if len(raw)>CONTROL_BYTES or not raw.endswith(b"\n"): self.bad.set(); return
                    value=json.loads(raw)
                    if value=={"op":"stop"}: self.stop.set(); return
                    if not isinstance(value,dict) or self.expected is None or value.get("point_seq")!=self.expected:
                        self.bad.set(); return
                    try: self.queue.put_nowait(value)
                    except queue.Full: self.bad.set(); return
            except Exception: self.bad.set()
        self.thread=threading.Thread(target=read,daemon=True); self.thread.start()
    async def ack(self,seq):
        deadline=time.monotonic()+ACK_TIMEOUT_S
        while True:
            if self.bad.is_set(): raise TransportError("protocol_error","Stream control overflow or malformed control")
            if self.stop.is_set(): raise StreamStopped()
            try: value=self.queue.get_nowait()
            except queue.Empty: value=None
            if value is not None:
                if (not isinstance(value,dict) or set(value)!={"op","point_seq","durable","stop"} or
                    value["op"]!="ack" or type(value["point_seq"]) is not int or value["point_seq"]!=seq or
                    value["durable"] is not True or type(value["stop"]) is not bool):
                    raise TransportError("protocol_error","Stream requires exact ordered durable ACK")
                self.expected=None
                return value["stop"]
            if time.monotonic()>=deadline:
                raise TransportError("timeout","Durable stream ACK deadline elapsed; no retry")
            await asyncio.sleep(.01)

class Session:
    def __init__(self,start,sdk,spool,controls,send):
        self.start=start; self.sdk=sdk; self.spool=spool; self.controls=controls; self.send=send
        self.recorder=StreamRecorder(BOUNDED_PROFILE,spool)
        self.max_points=start["max_points"]; self.deadline=None
        sdk.budget.enable_stream()
        self.acknowledged=0; self.identity=None; self.cpu_rows=0
    def start_acquisition(self):
        self.deadline=time.monotonic()+self.start["duration_s"]
    def build_projection(self,readiness,pid,attrs,native,stamp):
        values=next(v for k,v in native["Processes"].items() if k==pid or k==str(pid))
        decoded=dict(zip(attrs,values)); memory=decoded.get("physFootprint")
        cpu=cpu_observation(decoded,native,first_snapshot=self.cpu_rows==0)
        self.cpu_rows+=1
        if memory is None: return None  # raw packet already durable; never fabricate zero
        identity=next(((k,decoded[k]) for k in ("uniqueID","startAbsTime") if decoded.get(k) is not None),None)
        if identity is not None:
            value=identity[1]
            if type(value) not in (str,int,float) or (type(value) is float and not math.isfinite(value)) or len(json.dumps(identity).encode())>1024:
                raise TransportError("source_semantics_unknown","Unbounded/unknown stream process identity")
        current=(pid,identity)
        if self.identity is not None and self.identity!=current:
            raise TransportError("target_disappeared","Stream process instance changed; new session required")
        self.identity=current
        seq=self.acknowledged
        projection={"protocol":PROTOCOL,"session_id":self.start["session_id"],"point_seq":seq,
            "device_id":self.start["device_id"],"app_id":self.start["app_id"],"pid":pid,
            "instance":identity,"phys_footprint_bytes":memory,"host_observed_monotonic_ns":stamp,
            "provenance":self.sdk.execution,"source_version":self.sdk.source_version,
            "native_item_index":self.recorder.current_item_index,"cpu_observation":cpu,
            "process_observation":process_observation(decoded,cpu["native_window"])}
        return projection,self.recorder.packet_reference()
    async def publish(self,readiness,pid,attrs,native,stamp):
        item=self.build_projection(readiness,pid,attrs,native,stamp)
        if item is None: return False
        projection,packet_ref=item
        seq=self.acknowledged
        projection_ref=self.spool.append("point_projection",{"projection":projection,"packet_ref":packet_ref})
        if self.controls.bad.is_set() or not self.controls.queue.empty():
            raise TransportError("protocol_error","Unsolicited stream control before point")
        self.controls.expected=seq
        self.send({"type":"point",**projection,"evidence_ref":{"packet":packet_ref,"projection":projection_ref}})
        should_stop=await self.sdk.budget.guard(self.controls.ack(seq))
        self.acknowledged+=1
        self.sdk.budget.mark_durable_progress()
        if should_stop: raise StreamStopped()
        return True

async def capture(start,sdk,spool,controls,send):
    if start.get("capture_source") in ("combined_network","combined_network_30s"):
        from .network_combined import NetworkCombinedSession
        session=NetworkCombinedSession(start,sdk,spool,controls,send,stop_exception=StreamStopped)
    elif start.get("capture_source")=="combined":
        from .combined_stream import CombinedSession
        session=CombinedSession(start,sdk,spool,controls,send,stop_exception=StreamStopped)
    elif start.get("capture_source")=="graphics":
        from .graphics_stream import GraphicsSession
        session=GraphicsSession(start,sdk,spool,controls,send,stop_exception=StreamStopped)
    else: session=Session(start,sdk,spool,controls,send)
    request=validate_start(start)
    task=asyncio.create_task(perform_dvt_operation(request,sdk,stream=session))
    async def stop_watch():
        while not controls.stop.is_set() and not controls.bad.is_set(): await asyncio.sleep(.01)
    watcher=asyncio.create_task(stop_watch())
    status="complete"; trigger="point_limit"; code=None; reason="configured point limit reached"; details={}
    try:
        await asyncio.wait((task,watcher),return_when=asyncio.FIRST_COMPLETED)
        if watcher.done() and not task.done(): task.cancel()
        await task
    except StreamStopped as exc:
        status="cancelled"; trigger="stop_requested"; reason="receiver requested stop"
        details=getattr(exc,"dvt_evidence",{})
    except asyncio.CancelledError as exc:
        status="failed" if controls.bad.is_set() else "cancelled"
        trigger="error" if status=="failed" else "stop_requested"
        code="protocol_error" if status=="failed" else "cancelled"
        reason="malformed stream control" if status=="failed" else "receiver stopped stream"
        details=getattr(exc,"cleanup_evidence",{})
    except TimeoutError as exc:
        trigger="duration_limit"; reason="configured stream duration reached"
        details=getattr(exc,"dvt_evidence",{})
        if hasattr(session,"required_failure") and session.required_failure():
            status="failed"; trigger="error"; code="source_semantics_unknown"; reason=session.required_failure()
    except Exception as exc:
        if getattr(exc,"combined_point_limit",False):
            status="complete"; trigger="point_limit"; code=None; reason="configured combined observation event limit reached"
        else:
            status="failed"; trigger="error"; code=classify_error(exc); reason=str(exc)[:2048]
        details=exc.evidence if isinstance(exc,TransportError) else getattr(exc,"dvt_evidence",{})
    finally:
        watcher.cancel(); await asyncio.gather(watcher,return_exceptions=True)
        if not task.done(): task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    cleanup=task.result().get("cleanup",[]) if not task.cancelled() and task.exception() is None else (details or {}).get("cleanup",[])
    if status=="complete" and trigger=="point_limit" and getattr(session,"end_trigger",None)=="duration_limit":
        trigger="duration_limit"; reason="configured stream duration reached"
    terminal={"type":"terminal","protocol":PROTOCOL,"session_id":start["session_id"],"status":status,
        "termination_trigger":trigger,"code":code,"reason":reason,"worker_acknowledged_points":session.acknowledged,
        "cleanup":cleanup,"remote_cleanup":"unknown"}
    if sdk.execution=="synthetic" and hasattr(sdk,"calls"):
        details={**(details or {}),"synthetic_sdk_calls":sdk.calls[:200]}
    if hasattr(session,"required_failure") and status=="complete" and session.required_failure():
        status="failed"; trigger="error"; code="source_semantics_unknown"; reason=session.required_failure()
        terminal.update(status=status,termination_trigger=trigger,code=code,reason=reason)
    if cleanup and any(c.get("status")!="local_call_returned" for c in cleanup) and terminal["status"]!="failed":
        terminal.update(status="failed",code="cleanup_failed",termination_trigger="error")
    if hasattr(session,"graphics_summary"): details={**(details or {}),"graphics":session.graphics_summary,"gpu_normalized":False}
    if hasattr(session,"combined_summary"): details={**(details or {}),"combined":session.combined_summary()}
    footer=spool.append("terminal",{"terminal":terminal,"details":details,
        "native_packets":session.recorder.snapshot(),"dtx":sdk.budget.snapshot()},footer=True)
    terminal["evidence_ref"]=footer
    send(terminal)

def main(*,sdk_factory=None):
    output=sys.stdout.buffer; spool=None
    def send(value): output.write(frame_bytes(value)); output.flush()
    try:
        raw=read_control_line(sys.stdin.buffer,65536)
        if len(raw)>65536 or not raw.endswith(b"\n"): raise TransportError("protocol_error","Invalid bounded start line")
        start=json.loads(raw); validate_start(start)
        spool=EvidenceSpool(start["evidence_dir"],start["session_id"])
        spool.append("start",start)
        controls=Controls(sys.stdin.buffer)
        with contextlib.redirect_stdout(sys.stderr):
            sdk=(sdk_factory or PmdDvtSDK)()
            if start.get("capture_source") in ("graphics","combined","combined_network","combined_network_30s") and sdk.execution=="device_capture": sdk.prepare_graphics()
            if start.get("capture_source") in ("combined_network","combined_network_30s") and sdk.execution=="device_capture": sdk.prepare_network()
            asyncio.run(capture(start,sdk,spool,controls,send))
    except Exception as exc:
        candidate=locals().get("start")
        send({"type":"terminal","protocol":PROTOCOL,"session_id":candidate.get("session_id") if isinstance(candidate,dict) else None,
            "status":"failed","termination_trigger":"error","code":classify_error(exc),"reason":str(exc)[:2048],
            "worker_acknowledged_points":0,"remote_cleanup":"unknown"})
    finally:
        if spool is not None: spool.close()
    return 0

if __name__=="__main__": raise SystemExit(main())
