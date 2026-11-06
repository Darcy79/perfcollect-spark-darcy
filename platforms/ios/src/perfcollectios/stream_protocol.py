"""Small framed protocol; limits terminate a stream, never defer point emission."""
import json
import struct
import re
from .capacity import BOUNDED_PROFILE
from .transport import TransportError
from .stream_limits import MAX_POINTS,MAX_DURATION_S,DEFAULT_POINTS,DEFAULT_DURATION_S

PROTOCOL="perfcollectios-live-v1"
STREAM_PROFILE="sdk_standard_paced_stream"
COMBINED_PROFILE="sdk_sysmon_graphics_combined_30s"
NETWORK_COMBINED_PROFILE="sdk_sysmon_graphics_network_15s"
NETWORK_30_PROFILE="sdk_sysmon_graphics_network_30s"
FRAME_BYTES=128*1024
CONTROL_BYTES=4096
ACK_TIMEOUT_S=.5

def validate_start(value):
    keys={"protocol","op","session_id","device_id","app_id","max_points","duration_s","interval_ms","evidence_dir"}
    if not isinstance(value,dict) or set(value) not in (keys,keys|{"capture_source"}) or value.get("protocol")!=PROTOCOL or value.get("op")!="start":
        raise TransportError("protocol_error","Invalid stream start")
    source=value.get("capture_source","sysmon")
    if source not in ("sysmon","graphics","combined","combined_network","combined_network_30s"): raise TransportError("protocol_error","Unknown controlled capture source")
    if type(value["max_points"]) is not int or not 1<=value["max_points"]<=MAX_POINTS:
        raise TransportError("protocol_error","Stream max_points must be 1..120")
    if type(value["duration_s"]) not in (int,float) or not 1<=value["duration_s"]<=MAX_DURATION_S:
        raise TransportError("protocol_error","Stream duration must be 1..60s")
    if type(value["interval_ms"]) is not int or not 100<=value["interval_ms"]<=60000:
        raise TransportError("protocol_error","Invalid stream interval")
    for key in ("session_id","device_id","app_id","evidence_dir"):
        if not isinstance(value[key],str) or not value[key] or len(value[key])>1024:
            raise TransportError("protocol_error","Missing bounded stream field: "+key)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",value["session_id"]):
        raise TransportError("protocol_error","Unsafe stream session identifier")
    if len(json.dumps(value,ensure_ascii=False,separators=(",",":")).encode())+1>2048:
        raise TransportError("budget_exceeded","Stream start exceeds 2KiB")
    if source=="graphics" and (value["duration_s"]>10 or value["max_points"]>16):
        raise TransportError("protocol_error","Graphics first route is bounded to 10s/16 observations")
    if source=="combined" and (value["duration_s"]>30 or not 6<=value["max_points"]<=96):
        raise TransportError("protocol_error","Combined experiment is bounded to 30s/6..96 observation events")
    if source=="combined_network" and (value["duration_s"]>15 or not 9<=value["max_points"]<=72):
        raise TransportError("protocol_error","Network combined experiment is bounded to 15s/9..72 observation events")
    if source=="combined_network_30s" and (value["duration_s"]>30 or not 9<=value["max_points"]<=112):
        raise TransportError("protocol_error","Network30 experiment is bounded to 30s/9..112 observation events")
    return {"operation":"dvt_graphics" if source=="graphics" else "dvt_sample","device_id":value["device_id"],"app_id":value["app_id"],
            "connection_type":"USB","route_policy":"auto","target_policy":"sysmon_observe",
            "sysmon_profile":BOUNDED_PROFILE,"batch_size":1,"interval_ms":value["interval_ms"],"native_cpu_probe":False}

def frame_bytes(value):
    raw=json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode("utf-8")
    if len(raw)>FRAME_BYTES: raise TransportError("budget_exceeded","Stream frame exceeds 128KiB")
    return struct.pack("<I",len(raw))+raw
