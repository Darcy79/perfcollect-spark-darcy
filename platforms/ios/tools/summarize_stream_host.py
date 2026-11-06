"""Summarize retained offline runs; sizes and host measurements are distinct."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios.capacity import BOUNDED_CAPACITY,capacity
from perfcollectios.stream_protocol import STREAM_PROFILE,FRAME_BYTES
from perfcollectios.stream_evidence import RAW_TOTAL

def stats(values): return {"min":min(values),"median":statistics.median(values),"max":max(values),"n":len(values)}
def phase(profile,name): return [e for e in profile["events"] if e["name"]==name]
def total_ms(profile,name): return sum(e["wall_ns"] for e in phase(profile,name))/1e6

def logical_packets(folder):
    sys.path.insert(0,str(ROOT/"tools"))
    from review_recorded_cpu import decode
    packets=[]
    for line in next(folder.glob("*.native.jsonl")).read_bytes().splitlines():
        record=json.loads(line); native=record["value"]
        if record["kind"]!="native_record" or native["kind"]!="sdk_packet": continue
        packet=decode(native["value"])
        if isinstance(packet,list) and any("Processes" in item for item in packet): packets.append(packet)
    return packets

def main():
    p=argparse.ArgumentParser(); p.add_argument("--runs",type=Path,required=True)
    p.add_argument("--stop-runs",type=Path,required=True); p.add_argument("--slow-runs",type=Path,required=True)
    p.add_argument("--bundle",type=Path,required=True); p.add_argument("--output",type=Path,required=True)
    args=p.parse_args(); grouped={"memory":[],"all":[]}; scenarios=[]
    originals_logical=logical_packets(args.bundle)
    for folder in (args.runs,args.stop_runs,args.slow_runs):
        index=json.loads((folder/"index.json").read_text(encoding="utf-8"))
        for item in index["cases"]:
            assert item["returncode"]==0
            path=Path(item["folder"])
            worker=json.loads((path/"worker-profile.json").read_text(encoding="utf-8"))
            parent=json.loads((path/"collector-profile.json").read_text(encoding="utf-8"))
            assert worker["benchmark_script_sha256"]==parent["benchmark_script_sha256"]==hashlib.sha256((ROOT/"tools/measure_stream_host.py").read_bytes()).hexdigest()
            summary=parent["summary"]; scenario=item["scenario"]
            replay_logical=logical_packets(path)
            assert replay_logical==originals_logical[:len(replay_logical)],str(path)
            scenarios.append({"folder":str(path.resolve()),"variant":item["variant"],"scenario":scenario,
                "status":summary["status"],"saved_points":summary["sample_count"],
                "worker_ack_points":summary["stream_terminal"]["worker_acknowledged_points"],
                "worker_returncode":summary["stream_terminal"]["worker_returncode"],
                "source_packets_released":len(phase(worker,"source_packet_released"))})
            if scenario=="normal": grouped[item["variant"]].append((worker,parent))
    modes={}
    for name,runs in grouped.items():
        assert len(runs)==3
        data={}
        for role,index in (("worker",0),("collector",1)):
            data[role]={"peak_rss_bytes":stats([r[index]["final_memory"]["peak_rss_bytes"] for r in runs]),
                "end_private_bytes":stats([r[index]["final_memory"]["private_bytes"] for r in runs]),
                "process_cpu_ms":stats([r[index]["cpu_ns"]/1e6 for r in runs]),
                "wall_ms":stats([r[index]["wall_ns"]/1e6 for r in runs]),
                "one_core_cpu_percent_over_burst":stats([r[index]["one_core_cpu_percent_over_run"] for r in runs])}
        data["worker_stage_wall_ms_for_three_packets"]={label:stats([total_ms(w,label) for w,c in runs]) for label in
            ("saved_json_and_tagged_decode_setup","reconstructed_binary_plist_build","reconstructed_binary_plist_decode",
             "tagged_native_encode","native_record_including_encode_hash_and_write","evidence_record_write_including_hash_and_fsync",
             "fsync","frame_serialize","capture_worker_main")}
        data["collector_stage_wall_ms"]={label:stats([total_ms(c,label) for w,c in runs]) for label in
            ("public_receiver_emit_fsync","collector_capture","final_archive_verify")}
        data["worker_capture_cpu_ms"]=stats([sum(e["cpu_ns"] for e in phase(w,"capture_worker_main"))/1e6 for w,c in runs])
        data["sample_event_bytes"]=stats([e["bytes"] for w,c in runs for e in c["event_sizes"] if e["event"]=="sample_batch"])
        data["point_frame_bytes_including_four_byte_prefix"]=stats([e["bytes"] for w,c in runs for e in phase(w,"frame_ready") if e["frame_type"]=="point"])
        latency=[]; source_to_frame=[]; frame_to_durable=[]; unlock_gap=[]
        for w,c in runs:
            source=phase(w,"source_packet_released"); frames=[e for e in phase(w,"frame_ready") if e["frame_type"]=="point"]
            durable=phase(c,"point_durable")
            for s,f,d in zip(source,frames,durable):
                assert s["point_seq"]==f["point_seq"]==d["point_seq"] and s["at_ns"]<=f["at_ns"]<=d["at_ns"]
                latency.append((d["at_ns"]-s["at_ns"])/1e6); source_to_frame.append((f["at_ns"]-s["at_ns"])/1e6)
                frame_to_durable.append((d["at_ns"]-f["at_ns"])/1e6)
            for d,s in zip(durable,source[1:]):
                assert d["at_ns"]<=s["at_ns"]
                unlock_gap.append((s["at_ns"]-d["at_ns"])/1e6)
        data["source_release_to_durable_ms"]=stats(latency)
        data["source_release_to_frame_ready_ms"]=stats(source_to_frame)
        data["frame_ready_to_durable_ms"]=stats(frame_to_durable)
        data["previous_durable_to_next_source_ms"]=stats(unlock_gap)
        data["saved_sidecar_bytes"]=stats([c["archive"]["files"][0]["bytes"] for w,c in runs])
        modes[name]=data
    originals=[]
    original_report=next(p for p in args.bundle.glob("*.jsonl") if not p.name.endswith(".native.jsonl"))
    for line in original_report.read_bytes().splitlines(keepends=True):
        event=json.loads(line)
        if event.get("event")=="sample_batch": originals.append(len(line))
    output={"adapter_version":"0.17.1","device_commands":False,"phone_overhead_measured":False,
        "production_full_sdk_usb_rsd_stack_measured":False,"web_ui_or_browser_measured":False,
        "all_replayed_packet_values_equal_saved_packets":True,"original_tagged_container_identity_preserved":False,
        "measurement":"3 repeats per memory/all mode; burst offline replay, not measured 1Hz CPU or throughput",
        "stage_times_overlap":True,"limits_bytes":{"legacy_single_bounded_event":BOUNDED_CAPACITY.event,
            "current_stream_event":capacity(STREAM_PROFILE).event,"worker_frame_json":FRAME_BYTES,"sidecar_total":RAW_TOTAL},
        "original_public_sample_line_bytes_including_newline":originals,
        "saved_packet_sizes":grouped["all"][0][0]["packet_sizes"],"modes":modes,"scenarios":scenarios,
        "clock_info":grouped["all"][0][0]["clock_info"],
        "benchmark_script_sha256":hashlib.sha256((ROOT/"tools/measure_stream_host.py").read_bytes()).hexdigest(),
        "source_sha256":{str(f.relative_to(ROOT)):hashlib.sha256(f.read_bytes()).hexdigest() for f in (ROOT/"src/perfcollectios").glob("*.py")},
        "limitations":["Saved native packet sizes are tagged SDK-decoded JSON, not original DTX wire byte counts",
            "Binary plists were reconstructed with archive(); build/setup cost is replay-only",
            "Worker is FakeRsdSDK with real pinned bpylist2 decode, not the complete production SDK networking runtime",
            "RSS includes fixtures/imports/monitor; excludes browser and later telemetry JSON serialization; 10ms RSS sampling may miss spikes, OS peak is also reported",
            "CPU is per-process time including monitor; short-span zero CPU can reflect accounting granularity",
            "No phone CPU, memory, instrument daemon, battery, or frame overhead A/B exists",
            "Only three repeats and one input/device record; do not treat as production capacity certification"]}
    args.output.write_text(json.dumps(output,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"modes":list(modes),"runs":len(scenarios),"verified":True,"phone_overhead_measured":False}))

if __name__=="__main__": main()
