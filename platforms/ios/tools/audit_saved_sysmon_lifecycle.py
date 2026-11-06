"""Read-only saved Sysmontap lifecycle audit and fake-SDK replay; never device I/O."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import statistics
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests")]

def decoded(value):
    if isinstance(value,list): return [decoded(v) for v in value]
    if isinstance(value,dict):
        if value.get("$type")=="dict": return {decoded(k):decoded(v) for k,v in value["items"]}
        if value.get("$type") in ("tuple","list_subclass"): return [decoded(v) for v in value["items"]]
    return value

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    report=args.report.resolve(); before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in report.parent.iterdir() if p.is_file()}
    events=[json.loads(line) for line in report.read_bytes().splitlines()]
    samples=[sample for event in events if event.get("event")=="sample_batch" for sample in event["payload"]["samples"]]
    pid=samples[0]["target"]["process_id"]
    manifest=json.loads(report.with_suffix(".evidence.json").read_text(encoding="utf-8"))
    from perfcollectios.stream_archive import verify_stream_archive
    archive=verify_stream_archive(report.parent,events[0]["session_id"],references=manifest["references"])
    sidecar=report.parent/archive["files"][0]["file"]
    observations=[]; final_row=None; terminal=None
    for line in sidecar.read_bytes().splitlines():
        record=json.loads(line); value=record["value"]
        if record["kind"]=="terminal": terminal=value
        if record["kind"]!="native_record" or value["kind"]!="sdk_packet": continue
        packet=decoded(value["value"])
        for index,row in enumerate(packet if isinstance(packet,list) else [packet]):
            if not isinstance(row,dict) or "Processes" not in row: continue
            processes=row["Processes"]
            entry={"sidecar_seq":record["seq"],"sdk_packet_index":value["sdk_packet_index"],"item_index":index,
                "host_monotonic_ns":value["host_monotonic_ns"],"keys":list(row),"event_type":row.get("Type"),
                "process_count":len(processes),"bound_pid_present":pid in processes or str(pid) in processes,
                "dead_processes":row.get("DeadProcesses"),"start_native":row.get("StartMachAbsTime"),"end_native":row.get("EndMachAbsTime")}
            observations.append(entry); final_row=row
    from fake_dvt_sdk import FakeDvtSDK
    from perfcollectios.dvt_api import perform_dvt_operation
    from perfcollectios.transport import TransportError
    from test_production_dvt import request
    replay=None
    try:
        asyncio.run(perform_dvt_operation(request(batch_size=1,sysmon_profile="sdk_standard_paced_bounded"),FakeDvtSDK(pids=[pid],rows=[final_row])))
    except TransportError as exc:
        replay={"execution":"synthetic_fake_sdk_with_saved_final_decoded_row","code":exc.code,"reason":str(exc),"evidence":exc.evidence}
    assert replay and replay["code"]=="target_disappeared",replay
    after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in report.parent.iterdir() if p.is_file()}
    assert before==after
    times=[o["host_monotonic_ns"] for o in observations]
    result={"device_commands":False,"report":str(report),"source_files_sha256":before,"source_files_unchanged":True,
        "archive":archive,"bound_pid":pid,"published_points":len(samples),"process_observations":observations,
        "median_packet_interval_ms":statistics.median([(b-a)/1e6 for a,b in zip(times,times[1:])]),
        "original_terminal":terminal["terminal"],"original_binding_recheck":terminal["details"].get("binding_recheck"),
        "conclusion":"Final Type=5 event explicitly reports bound PID in DeadProcesses and omits it from Processes; termination cause unknown, bundle lookup may lag",
        "offline_final_row_replay":replay}
    with args.output.open("x",encoding="utf-8") as output: json.dump(result,output,ensure_ascii=False,indent=2)
    print(json.dumps({"published_points":len(samples),"process_packets":len(observations),"final_dead_processes":observations[-1]["dead_processes"],"replay_code":replay["code"],"references_checked":archive["references_checked"]}))

if __name__=="__main__": main()
