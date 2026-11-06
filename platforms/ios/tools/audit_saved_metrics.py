"""Audit saved process/system raw fields and pinned SDK source, without SDK import."""
import ast
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tools")]
from review_recorded_cpu import decode
from perfcollectios.stream_archive import verify_stream_archive
from perfcollectios.stream_process_fields import ALL_FIELDS

def main():
    bundle=Path(sys.argv[1]); output=Path(sys.argv[2])
    manifest_file=next(bundle.glob("*.evidence.json")); manifest=json.loads(manifest_file.read_text(encoding="utf-8"))
    archive=verify_stream_archive(bundle,manifest["session_id"],references=manifest["references"])
    sdk=ROOT/".venv-ios/Lib/site-packages/pymobiledevice3"
    files=["cli/developer/dvt/sysmon/process.py","cli/developer/dvt/sysmon/__init__.py",
        "services/dvt/instruments/sysmontap.py","services/dvt/instruments/graphics.py",
        "services/dvt/instruments/network_monitor.py","services/dvt/instruments/network_statistics.py","services/diagnostics.py"]
    source=(sdk/files[0]).read_text(encoding="utf-8")
    byte_fields=next(ast.literal_eval(node.value) for node in ast.parse(source).body
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="_BYTE_FIELDS" for t in node.targets))
    assert {field for field,*_ in ALL_FIELDS}<=byte_fields
    system_attrs=None; process_attrs=None; systems=[]; processes=[]
    with (bundle/archive["files"][0]["file"]).open(encoding="utf-8") as file:
        for line in file:
            record=json.loads(line); value=record["value"]
            if record["kind"]!="native_record" or value["kind"]!="sdk_packet": continue
            packet=decode(value["value"])
            if not isinstance(packet,list): continue
            for index,item in enumerate(packet):
                if "SystemAttributes" in item: system_attrs=item["SystemAttributes"]
                if "ProcessesAttributes" in item: process_attrs=item["ProcessesAttributes"]
                location={"record_seq":record["seq"],"item_index":index,"StartMachAbsTime":item.get("StartMachAbsTime"),"EndMachAbsTime":item.get("EndMachAbsTime")}
                if "System" in item:
                    assert len(system_attrs)==len(item["System"])
                    values=dict(zip(system_attrs,item["System"]))
                    assert values["physMemSize"]==values["vmUsedCount"]+values["vmFreeCount"]
                    systems.append({**location,"values":values,"CPUCount":item.get("CPUCount"),"EnabledCPUs":item.get("EnabledCPUs"),
                        "SystemCPUUsage":item.get("SystemCPUUsage"),"PerCPUUsage":item.get("PerCPUUsage")})
                if "Processes" in item:
                    row=item["Processes"].get(1189,item["Processes"].get("1189"))
                    if row is not None:
                        assert len(process_attrs)==len(row)
                        decoded=dict(zip(process_attrs,row))
                        processes.append({**location,"pid":decoded["pid"],"fields":{f:decoded.get(f) for f,*_ in ALL_FIELDS}})
    assert len(systems)==len(processes)==3
    decreases=[]
    for prev,current in zip(systems,systems[1:]):
        for field in ("netBytesIn","netBytesOut","netPacketsIn","netPacketsOut"):
            if current["values"][field]<prev["values"][field]:
                decreases.append({"field":field,"previous":prev["values"][field],"current":current["values"][field],"record_seq":current["record_seq"]})
    report={"device_commands_executed":False,"sdk_imported":False,"source_bundle":str(bundle.resolve()),"archive":archive,
        "sdk_source_sha256":{name:hashlib.sha256((sdk/name).read_bytes()).hexdigest() for name in files},
        "sdk_declared_byte_fields":sorted(byte_fields),"process_schema":process_attrs,"system_schema":system_attrs,
        "process_rows":processes,"system_rows":systems,"network_counter_decreases":decreases,
        "decisions":{"implemented":"nine bound-process memory byte fields and two disk byte counters, optional",
            "system_memory":"raw counts only; physMemSize must not be labeled bytes without source unit/page-size proof",
            "system_network":"raw device scope and decreasing observations; do not infer target rates",
            "system_cpu":"raw available, first snapshot unreliable per SDK; normalization/window deferred",
            "fps_frame_time_gpu_temperature":"not present in saved sysmontap rows; new service evidence needed; no query performed",
            "power":"excluded"}}
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"process_rows":len(processes),"system_rows":len(systems),"byte_fields":len(ALL_FIELDS),"network_decreases":len(decreases),"archive_verified":True}))

if __name__=="__main__": main()
