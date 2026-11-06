"""Read an existing stream bundle; never instantiate an SDK or query a device."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from perfcollectios.stream_archive import verify_stream_archive

def decode(value):
    if isinstance(value,list): return [decode(v) for v in value]
    if isinstance(value,dict):
        if value.get("$type")=="dict": return {decode(k):decode(v) for k,v in value["items"]}
        if value.get("$type") in ("list_subclass","list","tuple"): return [decode(v) for v in value["items"]]
        return {k:decode(v) for k,v in value.items()}
    return value

def main():
    parser=argparse.ArgumentParser(); parser.add_argument("bundle"); parser.add_argument("--output",required=True)
    args=parser.parse_args(); directory=Path(args.bundle)
    manifest_file=next(directory.glob("*.evidence.json")); manifest=json.loads(manifest_file.read_text(encoding="utf-8"))
    verified=verify_stream_archive(directory,manifest["session_id"],references=manifest["references"])
    report_file=directory/manifest_file.name.replace(".evidence.json",".jsonl")
    events=[json.loads(line) for line in report_file.read_text(encoding="utf-8").splitlines()]
    samples=[e for e in events if e.get("event")=="sample_batch"]
    projections=[]
    for sample in samples:
        raw=sample["payload"]["raw_evidence"]
        assert hashlib.sha256(raw["text"].encode()).hexdigest()==raw["sha256"]
        row=sample["payload"]["samples"][0]
        projections.append({"pid":row["target"]["process_id"],"memory_bytes":row["metrics"]["memory.phys_footprint_bytes"]["value"],
            "reference":json.loads(raw["text"])["native_evidence_ref"]["packet"]})
    assert len({p["pid"] for p in projections})==1
    pid=projections[0]["pid"]; attrs=None; rows=[]; systems=[]; previous=None
    with (directory/verified["files"][0]["file"]).open(encoding="utf-8") as file:
        for line in file:
            record=json.loads(line); native=record["value"]
            if record["kind"]!="native_record" or native["kind"]!="sdk_packet": continue
            packet=decode(native["value"])
            if not isinstance(packet,list): continue
            for item_index,item in enumerate(packet):
                if "ProcessesAttributes" in item: attrs=item["ProcessesAttributes"]
                if "PerCPUUsage" in item:
                    systems.append({k:item.get(k) for k in ("Type","CPUCount","EnabledCPUs","SystemCPUUsage","PerCPUUsage","StartMachAbsTime","EndMachAbsTime")})
                if "Processes" not in item: continue
                values=item["Processes"].get(pid,item["Processes"].get(str(pid)))
                if values is None: continue
                assert attrs is not None and len(attrs)==len(values) and len(set(attrs))==len(attrs)
                data=dict(zip(attrs,values))
                keys=("pid","uniqueID","startAbsTime","physFootprint","cpuUsage","cpuTotalUser","cpuTotalSystem","procAge","threadsUser","threadsSystem")
                row={k:data[k] for k in keys}
                row.update(record_seq=record["seq"],item_index=item_index,schema_length=len(attrs),
                    StartMachAbsTime=item["StartMachAbsTime"],EndMachAbsTime=item["EndMachAbsTime"],
                    packet_host_monotonic_ns=native["host_monotonic_ns"])
                if previous:
                    assert (data["pid"],data["uniqueID"],data["startAbsTime"])==(previous["pid"],previous["uniqueID"],previous["startAbsTime"])
                    row["cpu_delta_ns"]=data["cpuTotalUser"]+data["cpuTotalSystem"]-previous["cpuTotalUser"]-previous["cpuTotalSystem"]
                    row["proc_age_delta_ns"]=data["procAge"]-previous["procAge"]
                    row["diagnostic_ratio_percent"]=100*row["cpu_delta_ns"]/row["proc_age_delta_ns"]
                previous=data; rows.append(row)
    assert len(rows)==len(projections)==3
    for row,projection in zip(rows,projections):
        assert row["pid"]==projection["pid"] and row["physFootprint"]==projection["memory_bytes"] and row["record_seq"]==projection["reference"]["record_seq"]
    terminal=next(e["payload"] for e in events if e.get("event")=="session_end")
    assert terminal["status"]=="complete" and terminal["sample_count"]==3
    report={"bundle":str(directory.resolve()),"device_commands_executed":False,"sdk_imported":False,
        "archive":verified,"source_sha256":{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (manifest_file,report_file,directory/verified["files"][0]["file"])},
        "process_attributes":attrs,"target_pid":pid,"process_rows":rows,"system_rows":systems,
        "public_summary":terminal,"scope":"Existing device evidence only; diagnostic CPU comparison, no normalized CPU implementation"}
    source=ROOT/".venv-ios/Lib/site-packages/pymobiledevice3/cli/developer/dvt/sysmon/process.py"
    report["sdk_cli_source_sha256"]=hashlib.sha256(source.read_bytes()).hexdigest()
    Path(args.output).write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"archive_verified":True,"points":len(rows),"cpuUsage":[r["cpuUsage"] for r in rows],"diagnostic_ratio_percent":[r.get("diagnostic_ratio_percent") for r in rows]}))

if __name__=="__main__": main()
