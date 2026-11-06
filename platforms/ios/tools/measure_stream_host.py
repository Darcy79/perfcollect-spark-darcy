"""Reproducible, device-free full-packet replay and host-only measurement.

Binary plists are RECONSTRUCTED from saved SDK-decoded packets, not wire capture.
No production capture flags, queues, limits, or ACK deadlines are changed.
"""
import argparse
import asyncio
import contextlib
import ctypes
import faulthandler
import functools
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
import types

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests"),str(ROOT/"tools")]

@functools.lru_cache(maxsize=1)
def memory_api():
    class Counters(ctypes.Structure):
        _fields_=[("cb",ctypes.c_ulong),("PageFaultCount",ctypes.c_ulong)]+[(name,ctypes.c_size_t) for name in
            ("PeakWorkingSetSize","WorkingSetSize","QuotaPeakPagedPoolUsage","QuotaPagedPoolUsage",
             "QuotaPeakNonPagedPoolUsage","QuotaNonPagedPoolUsage","PagefileUsage","PeakPagefileUsage","PrivateUsage")]
    kernel=ctypes.WinDLL("kernel32",use_last_error=True); psapi=ctypes.WinDLL("psapi",use_last_error=True)
    kernel.GetCurrentProcess.restype=ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.c_ulong]
    return Counters,kernel,psapi

def memory():
    if os.name!="nt": return {"rss_bytes":None,"peak_rss_bytes":None,"private_bytes":None,"reason":"Windows measurement only"}
    Counters,kernel,psapi=memory_api()
    counters=Counters(); counters.cb=ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(),ctypes.byref(counters),counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"rss_bytes":counters.WorkingSetSize,"peak_rss_bytes":counters.PeakWorkingSetSize,"private_bytes":counters.PrivateUsage}

class Meter:
    def __init__(self):
        self.started=time.perf_counter_ns(); self.cpu=time.process_time_ns(); self.initial=memory()
        self.events=[]; self.samples=[]; self.stop=threading.Event()
        def monitor():
            while not self.stop.is_set():
                if len(self.samples)>=4096: return
                self.samples.append({"at_ns":time.perf_counter_ns(),**memory()})
                self.stop.wait(.01)
        self.thread=threading.Thread(target=monitor,daemon=True); self.thread.start()
    def event(self,name,**data):
        if len(self.events)>=4096: raise RuntimeError("Benchmark trace budget exceeded")
        self.events.append({"name":name,"at_ns":time.perf_counter_ns(),**data})
    @contextlib.contextmanager
    def span(self,name,**data):
        start=time.perf_counter_ns(); cpu=time.process_time_ns()
        try: yield
        finally: self.event(name,start_ns=start,wall_ns=time.perf_counter_ns()-start,cpu_ns=time.process_time_ns()-cpu,**data)
    def finish(self):
        self.stop.set(); self.thread.join(1)
        wall=time.perf_counter_ns()-self.started; cpu=time.process_time_ns()-self.cpu
        return {"actual_pid":os.getpid(),"python":sys.executable,"initial_memory":self.initial,"final_memory":memory(),
            "wall_ns":wall,"cpu_ns":cpu,"one_core_cpu_percent_over_run":100*cpu/wall,
            "samples":self.samples,"events":self.events,"sampling_interval_ms":10,
            "clock_info":{name:vars(time.get_clock_info(name)) for name in ("perf_counter","monotonic","process_time")},
            "benchmark_script_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "scope":"Host process only; fixture/import/instrumentation overhead included. Not phone overhead."}

def saved_packets(bundle):
    from review_recorded_cpu import decode
    from perfcollectios.stream_archive import verify_stream_archive
    manifest=json.loads(next(bundle.glob("*.evidence.json")).read_text(encoding="utf-8"))
    verify_stream_archive(bundle,manifest["session_id"],references=manifest["references"])
    packets=[]; sizes=[]; attrs=None; sys_attrs=None
    for line in (bundle/manifest["files"][0]["file"]).read_bytes().splitlines(keepends=True):
        record=json.loads(line); native=record["value"]
        if record["kind"]!="native_record" or native["kind"]!="sdk_packet": continue
        packet=decode(native["value"])
        if not isinstance(packet,list) or not any("Processes" in row for row in packet): continue
        packets.append(packet)
        sizes.append({"record_seq":record["seq"],"saved_sidecar_line_bytes":len(line),
            "saved_tagged_packet_json_bytes":len(json.dumps(native["value"],ensure_ascii=False,separators=(",",":"),sort_keys=True).encode())})
        for item in packet:
            attrs=item.get("ProcessesAttributes",attrs); sys_attrs=item.get("SystemAttributes",sys_attrs)
    assert len(packets)==3 and attrs and sys_attrs
    return packets,attrs,sys_attrs,sizes

def worker(args):
    meter=Meter()
    # Prime the Windows loop's host-only wakeup socket before prohibiting IO.
    loop=asyncio.new_event_loop()
    asyncio.run=lambda coroutine:loop.run_until_complete(coroutine)
    def audit(event,values):
        if event in {"socket.connect","socket.connect_ex","socket.bind","socket.sendto","socket.sendmsg","socket.getaddrinfo","subprocess.Popen","os.system"}:
            raise AssertionError("Offline benchmark forbids "+event)
    sys.addaudithook(audit)
    with meter.span("saved_json_and_tagged_decode_setup"):
        packets,attrs,sys_attrs,sizes=saved_packets(args.bundle)
    with meter.span("archiver_import"):
        from bpylist2 import archiver
    binaries=[]
    for seq,packet in enumerate(packets):
        with meter.span("reconstructed_binary_plist_build",point_seq=seq): binaries.append(archiver.archive(packet))
        sizes[seq]["reconstructed_plist_bytes"]=len(binaries[-1])
    from fake_dvt_sdk import FakeRsdSDK
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.native_packets import install_packet_hook
    from perfcollectios import stream_worker,stream_evidence,native_packets
    original_fsync=os.fsync
    def fsync(fd):
        with meter.span("fsync"): return original_fsync(fd)
    os.fsync=fsync
    for module,name,label in ((stream_evidence.EvidenceSpool,"append","evidence_record_write_including_hash_and_fsync"),
                              (stream_evidence.StreamRecorder,"record","native_record_including_encode_hash_and_write")):
        original=getattr(module,name)
        def wrap(*a,_original=original,_label=label,**kw):
            with meter.span(_label,kind=a[1] if len(a)>1 else None): return _original(*a,**kw)
        setattr(module,name,wrap)
    original_encode=native_packets.encode_native
    def encode(*a,**kw):
        with meter.span("tagged_native_encode"): return original_encode(*a,**kw)
    native_packets.encode_native=encode
    original_frame=stream_worker.frame_bytes
    def frame(value):
        with meter.span("frame_serialize",frame_type=value.get("type"),point_seq=value.get("point_seq")):
            raw=original_frame(value)
        meter.event("frame_ready",frame_type=value.get("type"),point_seq=value.get("point_seq"),bytes=len(raw))
        return raw
    stream_worker.frame_bytes=frame
    class Channel:
        def __init__(self,service): self._service=service; self.seq=-1
        async def receive_plist(self):
            if self.seq==-1: self.seq=0; return {"k":0,"tv":65536}
            seq=self.seq
            if seq>0:
                deadline=time.monotonic()+3
                while not (args.output/f"permit-{seq}.json").is_file():
                    if time.monotonic()>deadline: raise RuntimeError("Next packet blocked: previous point was not durably delivered")
                    await asyncio.sleep(.005)
            meter.event("source_packet_released",point_seq=seq)
            with meter.span("reconstructed_binary_plist_decode",point_seq=seq): decoded=archiver.unarchive(binaries[seq])
            self.seq+=1
            return decoded
    install_packet_hook(types.SimpleNamespace(TapMessageChannel=Channel))
    class SDK(FakeRsdSDK):
        bind_native_packets=PmdDvtSDK.bind_native_packets
        iter_native_rows=PmdDvtSDK.iter_native_rows
        source_version="saved-full-packets/reconstructed-plist-offline-replay"
        def __init__(self): super().__init__(debuggable=False,pids=[1189]); self_ref.append(self)
        def device_info(self,dvt):
            info=super().device_info(dvt)
            async def schema(): return attrs
            info.sysmon_process_attributes=schema
            return info
        async def standard_sysmon(self,dvt,interval_ms):
            return self.sysmon(dvt,process_attributes=attrs,system_attributes=sys_attrs,interval_ms=interval_ms)
        def sysmon(self,*a,**kw):
            base=super().sysmon(*a,**kw)
            class Tap:
                _config=base._config
                async def _service_ref(self): return await base._service_ref()
                async def __aenter__(self):
                    await base.__aenter__(); self.channel=Channel(await self._service_ref())
                    await self.channel.receive_plist(); return self
            return Tap()
    self_ref=[]
    try:
        with meter.span("capture_worker_main"):
            result=stream_worker.main(sdk_factory=SDK)
    finally:
        loop.close()
        profile=meter.finish(); profile.update(packet_sizes=sizes,sdk_calls=self_ref[0].calls if self_ref else [])
        (args.output/"worker-profile.json").write_text(json.dumps(profile,indent=2),encoding="utf-8")
    return result

def collector(args):
    meter=Meter()
    from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
    from perfcollectios.stream_transport import PersistentSysmonTransport
    from perfcollectios.stream_archive import verify_stream_archive
    source=ROOT.parents[1]/'collector/platform_capture.py'
    module=types.ModuleType("benchmark_public_receiver")
    exec(compile(source.read_bytes(),str(source),"exec"),module.__dict__)
    report=args.output/"public.jsonl"
    receiver=module.BatchReceiver(report,"host-measure","ios",execution="synthetic",capacity_profile="sdk_standard_paced_stream")
    stop=threading.Event(); point_events=[]; event_sizes=[]
    def emit(event):
        raw=json.dumps(event,ensure_ascii=False,allow_nan=False,separators=(",",":"),sort_keys=True).encode()
        event_sizes.append({"event":event["event"],"bytes":len(raw)})
        with meter.span("public_receiver_emit_fsync",event=event["event"]): ack=receiver.emit(event)
        if event["event"]=="sample_batch":
            seq=len(point_events); stamp=time.perf_counter_ns()
            point_events.append(event); meter.event("point_durable",point_seq=seq)
            if args.scenario=="slow": time.sleep(.7)
            if args.scenario=="stop": stop.set()
            (args.output/f"permit-{seq+1}.json").write_text(json.dumps({"point_seq":seq,"durable_at_ns":stamp}),encoding="utf-8")
        return ack
    transport=PersistentSysmonTransport(args.output,max_points=3,duration_s=10,execution="synthetic",
        include_cpu=args.all_fields,include_process_memory=args.all_fields,include_process_io=args.all_fields,
        preflight=lambda *a:{"ok":True,"execution":"synthetic"},command=[sys.executable,"-B","-X","faulthandler",str(Path(__file__).resolve()),
            "--worker","--bundle",str(args.bundle),"--output",str(args.output)])
    try:
        with meter.span("collector_capture"):
            try: summary=IOSAdapter(transport).collect(CaptureRequest("host-measure","SYNTHETIC-DVT","invalid.synthetic.dvt",max_batches=3),emit,stop)
            except CaptureFailure as exc: summary=exc.summary
    finally: receiver.close()
    refs=[]
    for event in point_events: refs.extend(json.loads(event["payload"]["raw_evidence"]["text"])["native_evidence_ref"].values())
    if summary.get("stream_terminal",{}).get("evidence_ref"): refs.append(summary["stream_terminal"]["evidence_ref"])
    with meter.span("final_archive_verify"): archive=verify_stream_archive(args.output,"host-measure",references=refs)
    profile=meter.finish(); profile.update(summary=summary,event_sizes=event_sizes,archive=archive,
        public_receiver_source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    (args.output/"collector-profile.json").write_text(json.dumps(profile,indent=2),encoding="utf-8")
    worker_profile=json.loads((args.output/"worker-profile.json").read_text(encoding="utf-8"))
    calls=worker_profile["sdk_calls"]
    assert calls.count("dvt_connect")==calls.count("tap_start")==calls.count("tap_stop")==calls.count("owned_rsd_open")==calls.count("owned_rsd_close")==1
    assert sum(isinstance(c,list) and c[0]=="lockdown_connect" for c in calls)==1
    assert summary["stream_terminal"]["worker_returncode"]==0
    durable=[e for e in profile["events"] if e["name"]=="point_durable"]
    releases=[e for e in worker_profile["events"] if e["name"]=="source_packet_released"]
    for release in releases:
        if release["point_seq"]: assert release["at_ns"]>=durable[release["point_seq"]-1]["at_ns"]
    expected={"normal":("complete",3,3),"stop":("cancelled",1,1),"slow":("failed",1,0)}[args.scenario]
    assert (summary["status"],summary["sample_count"],summary["stream_terminal"]["worker_acknowledged_points"])==expected,summary
    if args.scenario=="slow": assert summary["stream_terminal"]["code"]=="timeout"
    return 0

def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--bundle",type=Path,required=True); parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--worker",action="store_true"); parser.add_argument("--collector",action="store_true")
    parser.add_argument("--all-fields",action="store_true"); parser.add_argument("--scenario",choices=("normal","stop","slow"),default="normal")
    parser.add_argument("--repeats",type=int,default=3); args=parser.parse_args()
    faulthandler.enable()
    if os.name=="nt": ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    args.bundle=args.bundle.resolve(); args.output=args.output.resolve()
    if args.worker: return worker(args)
    if args.collector: return collector(args)
    if not 1<=args.repeats<=5: parser.error("repeats must be 1..5")
    args.output.mkdir(exist_ok=False)
    cases=[]
    for variant in ("memory","all"):
        for repeat in range(args.repeats):
            folder=args.output/f"{variant}-{repeat}"; folder.mkdir()
            command=[sys.executable,"-B","-X","faulthandler",str(Path(__file__).resolve()),"--collector","--bundle",str(args.bundle),"--output",str(folder),"--scenario",args.scenario]
            if variant=="all": command.append("--all-fields")
            with (folder/"stdout.txt").open("wb") as stdout,(folder/"stderr.txt").open("wb") as stderr:
                result=subprocess.run(command,stdout=stdout,stderr=stderr,timeout=30,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
            cases.append({"variant":variant,"repeat":repeat,"scenario":args.scenario,"returncode":result.returncode,"folder":str(folder)})
            (args.output/"index.json").write_text(json.dumps({"cases":cases},indent=2),encoding="utf-8")
            if result.returncode: return 1
    print(json.dumps({"runs":len(cases),"all_returned_zero":True,"device_commands":False}))
    return 0

if __name__=="__main__": raise SystemExit(main())
