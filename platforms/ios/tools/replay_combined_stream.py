"""Retained combined production worker/transport acceptance; synthetic, never phones."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import zipfile
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests")]

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--mode",choices=("normal","paced","slow_graphics","target_dead","graphics_close","cleanup_fail","network_paced","network_slow","network_close","network_cleanup_fail","network30_bytes","network30_before_first","network30_cleanup_hang"))
    parser.add_argument("--duration",type=float)
    parser.add_argument("--points",type=int)
    parser.add_argument("--include-gpu",action="store_true",help="Interpret existing Graphics utilization counters; no extra channel")
    parser.add_argument("--include-network",action="store_true",help="Opt-in experimental network source; default 15 seconds/72 events")
    parser.add_argument("--network-window",type=int,choices=(15,30),default=15,help="Explicitly select the 15s or 30s network profile")
    parser.add_argument("--stop-after",type=int,help="Synthetic user stop after this many received observations")
    args=parser.parse_args()
    if args.network_window==30 and not args.include_network: parser.error("--network-window 30 requires --include-network")
    if args.mode is None: args.mode="network_paced" if args.include_network else "paced"
    if args.duration is None: args.duration=args.network_window if args.include_network else 30
    if args.points is None: args.points=(112 if args.network_window==30 else 72) if args.include_network else 96
    if args.stop_after is not None and not 1<=args.stop_after<=args.points: parser.error("--stop-after must be within the requested observation budget")
    if os.name=="nt":
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    args.output=args.output.resolve(); args.output.mkdir(exist_ok=False)
    from test_combined_stream import CombinedTests
    from perfcollectios.stream_archive import verify_stream_archive
    result,events,_=CombinedTests().capture(args.output,args.mode,points=args.points,duration=args.duration,include_gpu=args.include_gpu,include_network=args.include_network,network_window_s=args.network_window,stop_after=args.stop_after)
    result["fixture"]="Saved complete Sysmontap packets repeated + synthetic Graphics/Network; not new device samples"
    result["requested"]={"mode":args.mode,"duration_s":args.duration,"max_observation_events":args.points,"include_gpu":args.include_gpu,"include_network":args.include_network,"network_window_s":args.network_window,"stop_after":args.stop_after}
    result["source_statistics"]={}
    refs=[]
    for source in (("sysmon","graphics","network") if args.include_network else ("sysmon","graphics")):
        points=[a for a in result["arrivals"] if a["source"]==source]
        intervals=[b["stamp"]["value"]-a["stamp"]["value"] for a,b in zip(points,points[1:])]
        result["source_statistics"][source]={"points":len(points),"first_point_latency_s":points[0]["arrival_s"] if points else None,
            "source_interval_median_ms":statistics.median(intervals)/1e6 if intervals else None,
            "clock_domain":points[0]["stamp"]["clock_domain"] if points else None}
    for event in events:
        if event["event"]=="sample_batch": refs.extend(json.loads(event["payload"]["raw_evidence"]["text"])["native_evidence_ref"].values())
    refs.append(result["summary"]["stream_terminal"]["evidence_ref"])
    archive=result["archive"]
    (args.output/"events.evidence.json").write_text(json.dumps({**archive,"references":refs},indent=2),encoding="utf-8")
    files=["events.jsonl","events.evidence.json"]+[item["file"] for item in archive["files"]]
    zipped=args.output/"combined-offline.zip"
    with zipfile.ZipFile(zipped,"x",compression=zipfile.ZIP_DEFLATED) as output:
        for name in files: output.write(args.output/name,arcname=name)
    moved=args.output/"moved-archive"; moved.mkdir()
    with zipfile.ZipFile(zipped) as incoming:
        assert set(incoming.namelist())==set(files)
        for name in files: (moved/name).write_bytes(incoming.read(name))
    assert verify_stream_archive(moved,"combined-test",references=refs)==archive
    result["zip_roundtrip_verified"]=True
    result["source_sha256"]={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/"src/perfcollectios").glob("*.py") if p.name!="temperature_source.py"}
    result["parallel_source_excluded"]=["temperature_source.py"]
    (args.output/"result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"status":result["summary"]["status"],"trigger":result["summary"]["termination_trigger"],"elapsed_s":result["elapsed_s"],
        "points":{s:v["points"] for s,v in result["source_statistics"].items()},"zip_verified":True}))
    return 0 if result["summary"]["status"]=="complete" or (result["summary"]["status"]=="cancelled" and args.stop_after is not None) else 1

if __name__=="__main__": raise SystemExit(main())
