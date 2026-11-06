"""Opt-in same-worker point delivery; full decoded snapshots stay in sidecars."""
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from .capacity import BOUNDED_PROFILE
from .pmd_api import SDK_VERSION
from .stream_evidence import RAW_TOTAL, RAW_RECORD, compact
from .stream_protocol import PROTOCOL, STREAM_PROFILE, FRAME_BYTES, MAX_POINTS, MAX_DURATION_S, validate_start
from .transport import RawBatch, TransportError, UnavailableTransport
from .stream_cpu import CPU_KEY,cpu_metric
from .stream_process_fields import selected_fields,process_metrics
from .stream_limits import DEFAULT_POINTS,DEFAULT_DURATION_S
from .stream_limits import MAX_NATIVE_RECORDS,MAX_HEARTBEATS,MAX_ARCHIVE_RECORDS,MAX_REFERENCES,MAX_SESSION_WIRE_BYTES,MAX_SESSION_FRAGMENTS

class StreamClient:
    def __init__(self,start,command):
        validate_start(start)
        self.start=start; self.root=Path(start["evidence_dir"]).resolve(strict=True)
        self.name="stream-"+start["session_id"]+".native.jsonl"
        self.frames=queue.Queue(maxsize=1); self.bad=threading.Event(); self.error=None
        self.terminal=None; self.acked=0; self.pending=None; self.stopping=False; self.stderr=bytearray()
        env=os.environ.copy(); env["PYTHONPATH"]=str(Path(__file__).resolve().parent.parent)+(os.pathsep+env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHONIOENCODING"]="utf-8"; env["PYTHONDONTWRITEBYTECODE"]="1"
        self.process=subprocess.Popen(tuple(command),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            env=env,creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
        def exact(n):
            result=bytearray()
            while len(result)<n:
                part=self.process.stdout.read(n-len(result))
                if not part: raise EOFError("Stream worker ended before terminal frame")
                result.extend(part)
            return bytes(result)
        def read():
            try:
                while True:
                    size=struct.unpack("<I",exact(4))[0]
                    if not 1<=size<=FRAME_BYTES: raise ValueError("Stream frame length exceeds bound")
                    value=json.loads(exact(size))
                    if not isinstance(value,dict): raise ValueError("Stream frame must be an object")
                    self.frames.put_nowait(value)
                    if value.get("type")=="terminal": return
            except Exception as exc: self.error=type(exc).__name__+": "+str(exc)[:512]; self.bad.set()
        def stderr():
            while True:
                part=self.process.stderr.read(4096)
                if not part: return
                if len(self.stderr)+len(part)>65536:
                    self.error="Stream stderr exceeds 64KiB"; self.bad.set(); return
                self.stderr.extend(part)
        def write_start():
            try:
                self.process.stdin.write(json.dumps(start,ensure_ascii=False,allow_nan=False).encode()+b"\n")
                self.process.stdin.flush()
            except Exception as exc: self.error=str(exc)[:512]; self.bad.set()
        self.threads=[threading.Thread(target=f,daemon=True) for f in (read,stderr,write_start)]
        for thread in self.threads: thread.start()
    def control(self,value):
        raw=compact(value)+b"\n"
        if len(raw)>4096: raise TransportError("protocol_error","Oversized stream control")
        try: self.process.stdin.write(raw); self.process.stdin.flush()
        except (OSError,ValueError) as exc: raise TransportError("service_unavailable","Stream control pipe closed") from exc
    def stop(self):
        if not self.stopping and self.terminal is None:
            self.stopping=True
            try: self.control({"op":"stop"})
            except TransportError: pass
    def receive(self,stop,timeout):
        deadline=time.monotonic()+timeout
        while True:
            if stop is not None and stop.is_set():
                self.stop(); raise TransportError("cancelled","Stream stop requested")
            if self.bad.is_set():
                raise TransportError("protocol_error",self.error or "Stream output backlog")
            try: value=self.frames.get(timeout=min(.02,max(0,deadline-time.monotonic())))
            except queue.Empty:
                if time.monotonic()>=deadline:
                    self.stop(); raise TransportError("timeout","Stream point/terminal deadline elapsed")
                continue
            if value.get("protocol")!=PROTOCOL or value.get("session_id")!=self.start["session_id"]:
                raise TransportError("protocol_error","Stream session/protocol mismatch")
            if value.get("type")=="terminal": self.terminal=value
            return value
    def verify_ref(self,ref,*,small=False):
        if not isinstance(ref,dict) or ref.get("file")!=self.name:
            raise TransportError("protocol_error","Unexpected stream evidence filename")
        offset,length=ref.get("offset"),ref.get("length")
        if type(offset) is not int or type(length) is not int or offset<0 or not 1<=length<=(65536 if small else RAW_RECORD) or offset+length>RAW_TOTAL:
            raise TransportError("protocol_error","Invalid evidence offset/length")
        path=self.root/self.name
        if path.resolve().parent!=self.root: raise TransportError("protocol_error","Evidence path escapes root")
        digest=hashlib.sha256(); parts=[]; remaining=length
        try:
            with path.open("rb") as file:
                file.seek(offset)
                while remaining:
                    chunk=file.read(min(65536,remaining))
                    if not chunk: raise TransportError("protocol_error","Incomplete durable evidence record")
                    digest.update(chunk); remaining-=len(chunk)
                    if small: parts.append(chunk)
        except OSError as exc:
            raise TransportError("internal_error","Local evidence sidecar read failed",evidence={"local_io":True,"stage":"read","errno":exc.errno}) from exc
        if digest.hexdigest()!=ref.get("sha256"):
            raise TransportError("protocol_error","Stream evidence hash mismatch")
        return json.loads(b"".join(parts)) if small else None
    def read_point(self,stop,timeout):
        if self.pending is not None: raise TransportError("protocol_error","Previous stream point has no durable ACK")
        frame=self.receive(stop,timeout)
        if frame["type"]=="terminal":
            if frame.get("status")!="complete":
                raise TransportError(frame.get("code") or "cancelled",frame.get("reason","Stream ended"))
            return None
        if frame.get("type")!="point" or type(frame.get("point_seq")) is not int or frame["point_seq"]!=self.acked:
            raise TransportError("protocol_error","Unordered or unknown stream point")
        refs=frame.get("evidence_ref",{})
        self.verify_ref(refs.get("packet"))
        stored=self.verify_ref(refs.get("projection"),small=True)
        projection={k:v for k,v in frame.items() if k not in ("type","evidence_ref")}
        if stored.get("kind")!="point_projection" or stored.get("value")!={"projection":projection,"packet_ref":refs["packet"]}:
            raise TransportError("protocol_error","Point does not match durable evidence projection")
        self.pending=frame["point_seq"]
        return frame
    def acknowledge(self,ack,stop):
        if ack.get("durable") is not True or self.pending is None:
            raise TransportError("protocol_error","Stream point requires durable receiver ACK")
        self.control({"op":"ack","point_seq":self.pending,"durable":True,"stop":stop.is_set()})
        self.acked+=1; self.pending=None
        if stop.is_set(): self.stopping=True
    def close(self):
        closing_started=time.monotonic()
        grace=10 if self.start.get("capture_source") in ("combined_network","combined_network_30s") else 8
        try:
            if self.terminal is None:
                if self.acked<self.start["max_points"]: self.stop()
                deadline=time.monotonic()+grace
                while self.terminal is None:
                    self.receive(None,max(.01,deadline-time.monotonic()))
                    if time.monotonic()>=deadline and self.terminal is None: raise TransportError("cleanup_failed","Stream terminal missing")
            if self.terminal.get("status")=="complete" and self.terminal.get("worker_acknowledged_points")!=self.acked:
                raise TransportError("protocol_error","Stream final ACK count mismatch")
            if self.terminal.get("evidence_ref"): self.verify_ref(self.terminal["evidence_ref"])
        finally:
            try: self.process.wait(timeout=max(.01,grace-(time.monotonic()-closing_started)))
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try: self.process.wait(timeout=.3)
                except subprocess.TimeoutExpired: self.process.kill(); self.process.wait(timeout=.5)
            try: self.process.stdin.close()
            except (OSError,ValueError): pass
            for thread in self.threads: thread.join(.5)
            for pipe in (self.process.stdout,self.process.stderr): pipe.close()
            if self.terminal is not None: self.terminal["worker_returncode"]=self.process.returncode
            if self.process.returncode!=0:
                if self.terminal is not None:
                    self.terminal["worker_exit_error"]={"code":"cleanup_failed","reason":"Stream worker exited abnormally","returncode":self.process.returncode}
                    if self.terminal.get("status")!="failed" or not self.terminal.get("code"):
                        self.terminal.update(status="failed",code="cleanup_failed",reason="Stream worker exited abnormally",termination_trigger="error")
                raise TransportError("cleanup_failed","Stream worker exited abnormally: "+str(self.process.returncode))

class PersistentSysmonTransport:
    requires_durable_ack=True
    timeout_defaults={"preflight":30,"first_batch":15,"read":10}
    def __init__(self,evidence_directory,*,max_points=DEFAULT_POINTS,duration_s=DEFAULT_DURATION_S,interval_ms=1000,
                 execution="device_capture",command=None,preflight=None,discovery=None,include_cpu=False,
                 include_process_memory=False,include_process_io=False):
        self.directory=Path(evidence_directory).resolve(strict=True)
        self.execution=execution; self.max_points=max_points; self.duration_s=duration_s; self.interval_ms=interval_ms
        if type(include_cpu) is not bool: raise ValueError("include_cpu must be bool")
        self.include_cpu=include_cpu
        for name,flag in (("include_process_memory",include_process_memory),("include_process_io",include_process_io)):
            if type(flag) is not bool: raise ValueError(name+" must be bool")
            setattr(self,name,flag)
        validate_start({"protocol":PROTOCOL,"op":"start","session_id":"validate","device_id":"validate",
            "app_id":"validate","evidence_dir":str(self.directory),"max_points":max_points,"duration_s":duration_s,"interval_ms":interval_ms})
        if execution not in ("synthetic","device_capture"): raise ValueError("Invalid stream provenance")
        self.factory=SimpleNamespace(sysmon_profile=STREAM_PROFILE)
        self.command=tuple(command or (sys.executable,"-B","-m","perfcollectios.stream_worker"))
        if preflight is None:
            if execution=="synthetic": raise ValueError("Synthetic stream requires injected preflight")
            from .production import VersionedDvtProviderFactory
            preflight=VersionedDvtProviderFactory(sysmon_profile=BOUNDED_PROFILE,target_policy="sysmon_observe").preflight
        self._preflight=preflight
        if discovery is None and execution=="device_capture":
            from .pmd_transport import PymobiledeviceTransport
            discovery=PymobiledeviceTransport()
        self.discovery=discovery or UnavailableTransport()
    def describe(self):
        return {"transport":"persistent sysmon stream","execution":self.execution,"sysmon_profile":STREAM_PROFILE,
            "max_event_bytes":1024*1024,"max_points":self.max_points,"duration_s":self.duration_s,
            "worker_reuse":True,"required_emit_ack":"durable","evidence_storage":"external fsynced SDK-decoded sidecar",
            "real_device_validation":"prior 0.17.1 three-point/13-metric device evidence exists separately; extended 60s path only offline validated",
            "duration_scope":"after tap start acknowledgement; setup has independent phase deadlines",
            "session_limits":{"max_points":MAX_POINTS,"max_duration_s":MAX_DURATION_S,"native_records":MAX_NATIVE_RECORDS,
                "heartbeats":MAX_HEARTBEATS,"sidecar_bytes":RAW_TOTAL,"archive_records":MAX_ARCHIVE_RECORDS,
                "archive_references":MAX_REFERENCES,"wire_bytes":MAX_SESSION_WIRE_BYTES,"wire_fragments":MAX_SESSION_FRAGMENTS},
            "include_cpu":self.include_cpu,
            "include_process_memory":self.include_process_memory,"include_process_io":self.include_process_io,
            "metrics":[{"key":"memory.phys_footprint_bytes","unit":"bytes","scope":"process"}]+(
                [{"key":CPU_KEY,"unit":"%","scope":"process","scale":"percent_of_one_core"}] if self.include_cpu else [])+[
                {"key":key,"unit":"bytes","scope":"process","native_field":field,"statistic":statistic}
                for field,key,label,statistic in selected_fields(self.include_process_memory,self.include_process_io)]}
    def validate_capture_request(self,request):
        if request.max_batches>self.max_points: raise ValueError("Stream request exceeds finite point limit")
    def preflight(self,*args): return self._preflight(*args)
    def discover(self,*args): return self.discovery.discover(*args)
    def apps(self,*args): return self.discovery.apps(*args)
    def create_capture(self,request):
        self.validate_capture_request(request)
        return _StreamHandle(self,request)

class _StreamHandle:
    def __init__(self,transport,request):
        self.transport=transport; self.request=request; self.client=None; self.end_reason="source exhausted"
        self.terminal_metadata=None; self.identity=None; self.previous=None
    def read_batch(self,stop,timeout):
        if self.client is None:
            start={"protocol":PROTOCOL,"op":"start","session_id":self.request.session_id,
                "device_id":self.request.device_id,"app_id":self.request.app_id,"max_points":self.request.max_batches,
                "duration_s":self.transport.duration_s,"interval_ms":self.transport.interval_ms,"evidence_dir":str(self.transport.directory)}
            self.client=StreamClient(start,self.transport.command)
        frame=self.client.read_point(stop,timeout)
        if frame is None:
            self.end_reason="stream duration limit reached" if self.client.terminal.get("termination_trigger")=="duration_limit" else "source exhausted"
            return None
        return self.map_frame(frame)
    def map_frame(self,frame):
        if frame.get("provenance")!=self.transport.execution or (frame.get("device_id"),frame.get("app_id"))!=(self.request.device_id,self.request.app_id):
            raise TransportError("protocol_error","Stream point target/provenance mismatch")
        if self.transport.execution=="device_capture" and frame.get("source_version")!="pymobiledevice3/"+SDK_VERSION:
            raise TransportError("unsupported_version","Unreviewed stream SDK version")
        pid,value,stamp=frame.get("pid"),frame.get("phys_footprint_bytes"),frame.get("host_observed_monotonic_ns")
        if type(pid) is not int or pid<=0 or type(value) is not int or value<0 or type(stamp) is not int or not 0<=stamp<=time.monotonic_ns():
            raise TransportError("protocol_error","Invalid stream PID/memory/timestamp")
        identity=(pid,frame.get("instance"))
        if self.identity is not None and identity!=self.identity: raise TransportError("target_disappeared","Stream identity changed")
        self.identity=identity
        synthetic=self.transport.execution=="synthetic"
        timing={"requested_interval_ns":self.transport.interval_ms*1000000,"effective_interval_ns":None,
            "source_interval_ns":None,"source_sequence":None,"adapter_observation_seq":frame["point_seq"],"interpolated":False,
            "host_observation_interval_ns":None if self.previous is None else stamp-self.previous,
            "reason":"Native cadence unverified; one worker/tap retained; no synthetic timer points"}
        self.previous=stamp
        metric={"value":value,"display_name":"Process physical footprint","unit":"bytes","scope":"process",
            "source":"synthetic_fixture" if synthetic else "pymobiledevice3.sysmontap.physFootprint",
            "source_version":frame["source_version"],"statistic":"gauge",
            "window":{"value":None,"unit":"s","reason":"Native window not established"},"availability":"supported",
            "semantic_status":"synthetic_only" if synthetic else "source_defined_unverified",
            "quality":"synthetic" if synthetic else "unverified","reason":"Full SDK evidence stored separately; accuracy not calibrated","sampling":timing}
        instance=frame.get("instance")
        target={"device_id":self.request.device_id,"app_id":self.request.app_id,"target_generation":self.request.target_generation,
            "device_id_source":"explicit worker binding","device_id_stability":"snapshot identity, not continuous proof",
            "process_id":pid,"process_instance":{"value":str(instance)} if instance else {"value":"unknown","reason":"No native instance identifier"}}
        from .target_capabilities import attribution
        target["attribution"]=attribution(self.request.app_id); target["observation_policy"]="sysmon_observe"
        row={"target":target,"metrics":{"memory.phys_footprint_bytes":metric},
            "source_timestamp":{"value":stamp,"unit":"ns","clock_domain":"host.monotonic.sysmon_observation"},"sequence":timing}
        if self.transport.include_cpu:
            row["metrics"][CPU_KEY]=cpu_metric(frame.get("cpu_observation"),synthetic=synthetic,
                source_version=frame["source_version"],timing=timing)
        row["metrics"].update(process_metrics(frame.get("process_observation"),
            include_memory=self.transport.include_process_memory,include_io=self.transport.include_process_io,
            synthetic=synthetic,source_version=frame["source_version"],timing=timing))
        raw=compact({"provenance":self.transport.execution,"samples":[row],"native_evidence_ref":frame["evidence_ref"],
            "stream":{"protocol":PROTOCOL,"worker_pid":self.client.process.pid,"point_seq":frame["point_seq"]}}).decode()
        return RawBatch(raw,"pymobiledevice3.sysmontap.stream",frame["source_version"],self.transport.execution,
            time.monotonic_ns(),datetime.now(timezone.utc).isoformat())
    def acknowledge_batch(self,ack,stop): self.client.acknowledge(ack,stop)
    def close(self):
        if self.client is not None:
            try: self.client.close()
            finally: self.terminal_metadata=self.client.terminal
