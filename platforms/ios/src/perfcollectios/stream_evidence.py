"""Append-only fsynced decoded evidence, separate from small point frames."""
import hashlib
import json
import os
from pathlib import Path
import re
from collections import deque
from .native_packets import NativePackets, is_heartbeat
from .transport import TransportError
from .stream_limits import MAX_NATIVE_RECORDS,MAX_NONHEARTBEAT_PACKETS,MAX_HEARTBEATS,MAX_ARCHIVE_RECORDS,REFERENCE_TAIL

RAW_TOTAL = 64*1024*1024
RAW_FOOTER = 512*1024
RAW_RECORD = 4*1024*1024+65536

def compact(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":")).encode("utf-8")

class EvidenceSpool:
    def __init__(self,directory,session_id):
        if not isinstance(session_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",session_id):
            raise ValueError("Stream session ID must be a safe 1..128 character identifier")
        try:
            self.root=Path(directory).resolve(strict=True)
            if not self.root.is_dir(): raise OSError("Evidence directory must exist")
            self.path=self.root/("stream-"+session_id+".native.jsonl")
            self.file=self.path.open("xb")
        except FileExistsError as exc:
            raise TransportError("protocol_error","Local evidence sidecar already exists; use a new session ID") from exc
        except OSError as exc:
            raise TransportError("internal_error","Local evidence sidecar creation failed",evidence={"local_io":True,"stage":"create","errno":exc.errno}) from exc
        self.failed=False
        self.seq=0; self.size=0; self.previous=None
        self.source_limits={}; self.source_kinds={}; self.source_bytes={}
    def append(self,kind,value,*,footer=False):
        if self.failed: raise TransportError("internal_error","Local evidence sidecar is unusable after write failure")
        if self.seq>=MAX_ARCHIVE_RECORDS-(0 if footer else 1):
            raise TransportError("budget_exceeded","Stream evidence record count quota exceeded")
        record={"seq":self.seq,"kind":kind,"previous_sha256":self.previous,"value":value}
        digest=hashlib.sha256(compact(record)).hexdigest()
        record["sha256"]=digest; raw=compact(record)+b"\n"
        if len(raw)>(RAW_FOOTER if footer else RAW_RECORD) or self.size+len(raw)>RAW_TOTAL-(0 if footer else RAW_FOOTER):
            raise TransportError("budget_exceeded","Stream evidence sidecar budget exceeded; no truncation")
        source=self.source_kinds.get(kind)
        if source in self.source_limits and self.source_bytes.get(source,0)+len(raw)>self.source_limits[source]:
            raise TransportError("budget_exceeded","Evidence source byte budget exceeded; no truncation",
                evidence={"source":source,"limit_bytes":self.source_limits[source],"used_bytes":self.source_bytes.get(source,0),"event_bytes":len(raw)})
        offset=self.size
        try:
            if self.file.write(raw)!=len(raw): raise OSError("Short evidence write")
            self.file.flush(); os.fsync(self.file.fileno())
        except OSError as exc:
            self.failed=True
            raise TransportError("internal_error","Local evidence sidecar write/fsync failed",evidence={"local_io":True,"stage":"write_fsync","errno":exc.errno}) from exc
        self.seq+=1; self.size+=len(raw); self.previous=digest
        if source is not None: self.source_bytes[source]=self.source_bytes.get(source,0)+len(raw)
        return {"file":self.path.name,"record_seq":record["seq"],"offset":offset,"length":len(raw),
                "sha256":hashlib.sha256(raw).hexdigest(),"chain_sha256":digest,
                "format":"sdk-decoded-sidecar-v1"}
    def close(self):
        try: self.file.close()
        except OSError as exc:
            raise TransportError("internal_error","Local evidence sidecar close failed",evidence={"local_io":True,"stage":"close","errno":exc.errno}) from exc

class StreamRecorder:
    """One full packet in RAM; all retained packets have independent file refs."""
    def __init__(self,profile,spool):
        self.inner=NativePackets(profile,heartbeat_limit=MAX_HEARTBEATS); self.spool=spool
        self.refs=deque(maxlen=REFERENCE_TAIL); self.packet_refs={}; self.native_count=0
        self.max_nonheartbeat_packets=MAX_NONHEARTBEAT_PACKETS
        self.current_item_index=None
    @property
    def phase(self): return self.inner.phase
    @phase.setter
    def phase(self,value): self.inner.phase=value
    @property
    def sequence_types(self): return self.inner.sequence_types
    @sequence_types.setter
    def sequence_types(self,value): self.inner.sequence_types=value
    @property
    def last_packet(self): return self.inner.last_packet
    def record(self,kind,value):
        # Keep one full record, a bounded metadata tail and only the current
        # packet ref. The authoritative global sequence is in the sidecar.
        if self.native_count>=MAX_NATIVE_RECORDS and not (kind=="sdk_packet" and is_heartbeat(value)):
            raise TransportError("budget_exceeded","Stream native record session quota exceeded")
        self.inner.records=[]; self.inner.bytes=0
        try:
            seq=self.inner.record(kind,value)
        except BaseException:
            if self.inner.records and isinstance(self.inner.records[-1],dict):
                self.spool.append("rejected_native_record",self.inner.records[-1])
            self.inner.records=[]
            raise
        if is_heartbeat(value) and kind=="sdk_packet": return None
        seq=self.native_count; entry=self.inner.records[-1]; entry["seq"]=seq
        if kind=="sdk_packet": self.inner.last_packet=seq
        entry["digest_format"]="sorted_compact_utf8_without_digest"
        entry["encoded_record_sha256"]=hashlib.sha256(compact({k:v for k,v in entry.items() if k!="encoded_record_sha256"})).hexdigest()
        ref=self.spool.append("native_record",entry)
        self.native_count+=1
        self.refs.append({"native_seq":seq,"kind":kind,**ref})
        if kind=="sdk_packet": self.packet_refs={seq:ref}
        self.inner.records=[]; self.inner.bytes=0
        return seq
    def packet_reference(self):
        if self.last_packet not in self.packet_refs:
            raise TransportError("protocol_error","Stream point has no durable complete packet reference")
        return dict(self.packet_refs[self.last_packet])
    def snapshot(self):
        return {"format":"sdk-decoded-stream-references-v2","records":list(self.refs),
                "record_reference_retention":"last_16_metadata_only; complete index in sidecar",
                "total_native_records":self.native_count,"native_record_limit":MAX_NATIVE_RECORDS,
                "heartbeat_summary":self.inner.heartbeat_summary,"raw_history_retained":"external_sidecar",
                "sdk_packets_seen":self.inner.sdk_packets_seen,"sidecar_bytes":self.spool.size,
                "scope":"SDK decoded evidence; not original DTX wire bytes"}
