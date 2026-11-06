"""Explicit, default-off Graphics probe. Without --execute it never imports the SDK."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute",action="store_true",help="Run exactly one device capture; no retries")
    parser.add_argument("--synthetic",action="store_true",help="Offline fixture worker instead of device capture")
    parser.add_argument("--synthetic-mode",choices=("normal","paced","close","hang","dispatch","exit_error"),default="normal")
    parser.add_argument("--device")
    parser.add_argument("--app",help="Selected app context only; FPS is whole display")
    parser.add_argument("--session",default="graphics-probe")
    parser.add_argument("--output",type=Path)
    parser.add_argument("--duration",type=float,default=10)
    parser.add_argument("--points",type=int,default=12)
    args=parser.parse_args()
    from perfcollectios.graphics_stream import GraphicsTransport
    if args.execute and args.synthetic: parser.error("Choose --execute or --synthetic")
    if not (args.execute or args.synthetic):
        print(json.dumps(GraphicsTransport(ROOT/"docs-local").describe(),ensure_ascii=False,indent=2))
        return 0
    if args.output is None: parser.error("Capture requires a fresh --output directory")
    if args.execute and (not args.device or not args.app): parser.error("--execute requires explicit --device and --app")
    options={}
    if args.synthetic:
        options={"execution":"synthetic","command":[sys.executable,"-B",str(ROOT/"tests/fake_graphics_stream_worker.py"),args.synthetic_mode],
            "preflight":lambda *a:{"ok":True,"execution":"synthetic"}}
    # Validate finite limits before creating any files or starting a worker.
    output=args.output.resolve()
    GraphicsTransport(ROOT/"docs-local",max_points=args.points,duration_s=args.duration,**options)
    from perfcollectios import IOSAdapter,CaptureRequest,CaptureFailure
    from perfcollectios.stream_archive import verify_stream_archive
    if os.name=="nt":
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    output.mkdir(exist_ok=False)
    transport=GraphicsTransport(output,max_points=args.points,duration_s=args.duration,**options)
    stop=threading.Event()
    signal.signal(signal.SIGINT,lambda *a:stop.set())
    references=[]
    with (output/"events.jsonl").open("x",encoding="utf-8") as stream:
        def emit(event):
            stream.write(json.dumps(event,ensure_ascii=False,allow_nan=False)+"\n")
            stream.flush(); os.fsync(stream.fileno())
            if event["event"]=="sample_batch":
                raw=json.loads(event["payload"]["raw_evidence"]["text"])
                references.extend(raw["native_evidence_ref"].values())
            return {"durable":True}
        request=CaptureRequest(args.session,args.device or "SYNTHETIC-DVT",args.app or "invalid.synthetic.dvt",max_batches=args.points)
        try: summary=IOSAdapter(transport).collect(request,emit,stop)
        except CaptureFailure as exc: summary=exc.summary
    footer=summary.get("stream_terminal",{}).get("evidence_ref")
    if footer: references.append(footer)
    archive=verify_stream_archive(output,args.session,references=references) if footer else None
    if archive:
        (output/"events.evidence.json").write_text(json.dumps(archive,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    report={"device_commands":bool(args.execute),"real_device_validation":"not_tested" if args.synthetic else "single_attempt",
        "transport":transport.describe(),"summary":summary,"archive":archive}
    (output/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"status":summary["status"],"sample_count":summary["sample_count"],"report":str(output/"report.json")},ensure_ascii=False))
    return 1 if summary["status"]=="failed" else 0

if __name__=="__main__": raise SystemExit(main())
