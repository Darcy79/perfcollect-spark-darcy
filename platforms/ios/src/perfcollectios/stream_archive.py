"""Offline archive gate: stream bounded sidecars, validate refs, retain no packet copies."""
import hashlib
import json
from pathlib import Path
import re
from .stream_evidence import RAW_TOTAL, RAW_RECORD, RAW_FOOTER, compact
from .transport import TransportError
from .stream_limits import MAX_ARCHIVE_RECORDS,MAX_REFERENCES

def verify_stream_archive(directory,session_id,*,references=(),allow_incomplete=False):
    """Return an archive manifest; caller copies the listed immutable file with events.

    references is a bounded iterable of packet/projection/footer ref dicts extracted
    from already validated public events. Incomplete archives are diagnostic only.
    No SDK import, device access, platform import, or writes.
    """
    if not isinstance(session_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",session_id):
        raise TransportError("protocol_error","Unsafe archive session ID")
    name="stream-"+session_id+".native.jsonl"
    rows=[]; previous=None; total=0; file_hash=hashlib.sha256(); terminal=None; last_kind=None
    try:
        root=Path(directory).resolve(strict=True); path=root/name
        if path.resolve(strict=True).parent!=root:
            raise TransportError("protocol_error","Archive sidecar escapes root")
        with path.open("rb") as file:
            while True:
                raw=file.readline(RAW_RECORD+1)
                if not raw: break
                total+=len(raw)
                if not raw.endswith(b"\n") or len(raw)>RAW_RECORD or total>RAW_TOTAL or len(rows)>=MAX_ARCHIVE_RECORDS:
                    raise TransportError("budget_exceeded","Invalid or oversized sidecar archive")
                value=json.loads(raw)
                if not isinstance(value,dict) or set(value)!={"seq","kind","previous_sha256","value","sha256"}:
                    raise TransportError("protocol_error","Invalid sidecar archive record")
                if type(value["seq"]) is not int or value["seq"]!=len(rows) or value["previous_sha256"]!=previous:
                    raise TransportError("protocol_error","Sidecar archive chain order mismatch")
                if not rows and (value["kind"]!="start" or not isinstance(value["value"],dict) or value["value"].get("session_id")!=session_id):
                    raise TransportError("protocol_error","Sidecar archive session mismatch")
                digest=hashlib.sha256(compact({k:v for k,v in value.items() if k!="sha256"})).hexdigest()
                if digest!=value["sha256"]:
                    raise TransportError("protocol_error","Sidecar archive chain hash mismatch")
                if terminal is not None:
                    raise TransportError("protocol_error","Data after sidecar terminal")
                if value["kind"]=="native_record":
                    native=value["value"]
                    if not isinstance(native,dict) or hashlib.sha256(compact({k:v for k,v in native.items() if k!="encoded_record_sha256"})).hexdigest()!=native.get("encoded_record_sha256"):
                        raise TransportError("protocol_error","Native record digest mismatch")
                if value["kind"]=="terminal":
                    if len(raw)>RAW_FOOTER: raise TransportError("budget_exceeded","Oversized sidecar footer")
                    terminal=value["value"]["terminal"]
                    if not isinstance(terminal,dict) or terminal.get("session_id")!=session_id or terminal.get("status") not in ("complete","failed","cancelled"):
                        raise TransportError("protocol_error","Invalid sidecar terminal")
                rows.append({"file":name,"record_seq":len(rows),"offset":total-len(raw),"length":len(raw),
                    "sha256":hashlib.sha256(raw).hexdigest(),"chain_sha256":digest,"format":"sdk-decoded-sidecar-v1"})
                previous=digest; last_kind=value["kind"]; file_hash.update(raw)
    except OSError as exc:
        raise TransportError("internal_error","Local sidecar archive read failed",evidence={"local_io":True,"stage":"archive_read","errno":exc.errno}) from exc
    except (ValueError,KeyError,TypeError) as exc:
        raise TransportError("protocol_error","Malformed sidecar archive") from exc
    if last_kind!="terminal" and not allow_incomplete:
        raise TransportError("protocol_error","Sidecar archive has no terminal; diagnostics only")
    count=0
    for ref in references:
        count+=1
        if count>MAX_REFERENCES: raise TransportError("budget_exceeded","Too many archive references")
        if not isinstance(ref,dict) or type(ref.get("record_seq")) is not int or not 0<=ref["record_seq"]<len(rows) or ref!=rows[ref["record_seq"]]:
            raise TransportError("protocol_error","Archive reference mismatch")
    return {"format":"sdk-decoded-sidecar-manifest-v1","session_id":session_id,
        "files":[{"file":name,"bytes":total,"sha256":file_hash.hexdigest()}],
        "records":len(rows),"references_checked":count,"final_chain_sha256":previous,
        "complete":last_kind=="terminal","terminal":terminal,"scope":"SDK decoded evidence, not DTX wire bytes"}
