"""Retained long-session acceptance; saved-packet replay only, never a phone probe."""
import argparse
import ctypes
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests")]

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--mode",choices=("fast","paced","heartbeat","target_exit","source_close"),default="fast")
    parser.add_argument("--points",type=int,default=60)
    parser.add_argument("--duration",type=float,default=60)
    parser.add_argument("--stop-after",type=int)
    parser.add_argument("--actual-sdk",action="store_true",help="Actual pinned DTX decoder over bounded synthetic fragments, no device")
    args=parser.parse_args()
    faulthandler.enable()
    if os.name=="nt": ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    args.output=args.output.resolve(); args.output.mkdir(exist_ok=False)
    from test_long_stream import LongStreamTests
    started=time.perf_counter()
    summary,events,archive,footer,visible=LongStreamTests().run_capture(args.output,mode=args.mode,points=args.points,
        duration=args.duration,stop_after=args.stop_after,actual_sdk=args.actual_sdk)
    points=[]
    for event in events:
        if event["event"]=="sample_batch":
            raw=json.loads(event["payload"]["raw_evidence"]["text"])
            points.append({"seq":raw["stream"]["point_seq"],"worker_pid":raw["stream"]["worker_pid"],
                "host_received_monotonic_ns":event["payload"]["host_received_monotonic_ns"]})
    report={"execution":"actual SDK fragmented synthetic payload replay" if args.actual_sdk else "offline saved full packets repeated; not new device samples","device_commands":False,
        "requested":{"max_points":args.points,"duration_s":args.duration,"mode":args.mode,"stop_after":args.stop_after,"actual_sdk":args.actual_sdk},
        "elapsed_s":round(time.perf_counter()-started,3),"summary":summary,"archive":archive,"footer":footer,
        "all_points_visible_before_terminal":all(visible),"points":points,
        "source_sha256":{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/"src/perfcollectios").glob("*.py")}}
    (args.output/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    assert summary["stream_terminal"]["worker_returncode"]==0 and all(visible)
    print(json.dumps({"status":summary["status"],"points":summary["sample_count"],"trigger":summary["termination_trigger"],"elapsed_s":report["elapsed_s"],"archive_records":archive["records"]}))
    return 0 if summary["status"]!="failed" or args.mode in ("target_exit","source_close") else 1

if __name__=="__main__": raise SystemExit(main())
