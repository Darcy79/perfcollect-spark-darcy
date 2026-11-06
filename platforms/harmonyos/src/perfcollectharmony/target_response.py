"""Describe reported target identity without inferring disappearance or ownership."""
import hashlib


def inspect_first_target(fields, requested_package):
    row = fields[0] if fields else {}
    raw_pid = row.get('ProcId', '')
    name = row.get('ProcAppName', '')
    valid_pid = isinstance(raw_pid, str) and raw_pid.isdecimal() and int(raw_pid) > 0
    pid = int(raw_pid) if valid_pid else None
    complete = valid_pid and isinstance(name, str) and bool(name)
    status = 'matched' if complete and name == requested_package else 'mismatch' if complete else 'unresolved'
    encoded = name.encode('utf-8') if isinstance(name, str) else b''
    return {'status': status, 'requested_package': requested_package, 'reported_pid': pid,
        'reported_name': encoded[:512].decode('utf-8', errors='ignore') if isinstance(name, str) else None,
        'reported_name_truncated': len(encoded) > 512,
        'reported_name_sha256': hashlib.sha256(encoded).hexdigest() if isinstance(name, str) else None,
        'evidence_kind': 'first_parsed_round_reported_identity',
        'requested_process_disappeared': 'not_proven',
        'tool_selection_algorithm': 'unverified',
        'action': 'continue_existing_batch_validation' if status == 'matched' else 'reject_whole_batch; no automatic fallback',
        'child_fields_policy': 'raw observations only; never substitute ChildProc data for selected process or mini-program'}
