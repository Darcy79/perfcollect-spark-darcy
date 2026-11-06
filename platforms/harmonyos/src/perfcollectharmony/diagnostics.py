"""Exclusive, bounded first-attempt evidence, outside normal capture history."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from .provenance import command_evidence

DIAGNOSTIC_TEXT_LIMIT = 131072  # per stream; all JSON escaping still fits 2 MiB
MAX_DIAGNOSTIC_BYTES = 2 * 1024 * 1024


def save_first_response(output: Path, *, package: str, key: str, command: str,
                       result, provenance: dict,
                       directory: Path | None = None) -> Path:
    directory = directory or output.with_name(output.name + '-diagnostics')
    directory.mkdir(parents=True, exist_ok=True)
    attempt = directory / (datetime.now().strftime('%Y%m%d_%H%M%S') + '-' + uuid.uuid4().hex)
    attempt.mkdir(exist_ok=False)
    record = {'schema_version': 1, 'kind': 'capture_attempt_response', 'sample_count': 0,
              'captured_at': datetime.now(timezone.utc).isoformat(),
              'package': package, 'connect_key': key, 'command': command,
              'provenance_versions': {name: provenance.get(name) for name in ('hdc', 'sp_daemon')},
              'raw_result': command_evidence(result, DIAGNOSTIC_TEXT_LIMIT) if result else None,
              'raw_policy': 'returned text within per-stream budget; oversize prefix+returned-text hash; transport completeness/omissions recorded separately, full original hash unknown when transport incomplete'}
    data = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(data) > MAX_DIAGNOSTIC_BYTES:
        raise OSError('diagnostic JSON exceeds bounded storage budget')
    path = attempt / 'response.json'
    with path.open('xb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def classify_attempt(response: Path, status: str, reason: str) -> None:
    data = {'kind': 'capture_attempt_outcome', 'status': status,
            'reason': reason[:4096], 'reason_truncated': len(reason) > 4096,
            'response': response.name, 'valid_samples_in_this_artifact': 0}
    with response.with_name('outcome.json').open('x', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
