"""Limits and payload fingerprints used to verify historical receive audits."""
import hashlib
import json

LIMITS={'records':65536,'bytes':32*1024**2,'record_bytes':2048,
    'writer_records':64,'writer_bytes':128*1024,'pending_messages':64,
    'fragment_groups':5,'fragments_per_message':64,'recent_messages':256,
    'close_s':2,'enqueue_wait_s':.05,'summary_bytes':64*1024}


def digest(value):return hashlib.sha256(value).hexdigest()


def fingerprint(kind,payload):
    if kind=='data':return {'domain':'Activity_DATA','length':len(payload),'sha256':digest(payload)}
    from .activity_frame_probe import _native_value,Limits
    value=_native_value(payload,Limits())
    raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
    if len(raw)>64*1024:raise AuditError('decoded_notification_fingerprint_bound')
    return {'domain':'decoded_notification_canonical_JSON','length':len(raw),'sha256':digest(raw)}


class AuditError(RuntimeError):
    code='receive_audit_failed'
    stage='receive_audit'
