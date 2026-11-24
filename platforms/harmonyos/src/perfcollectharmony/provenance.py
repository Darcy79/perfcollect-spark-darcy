"""Current-session evidence, explicitly unconfirmed semantics and identity."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re
import uuid

from .hdc import CommandResult, HdcError

EVIDENCE_LIMIT = 65536
CONTRACT_VERSION = 'harmony-raw-v2'
TIMING_CONTRACT = {
    'sample_time': 'SP_daemon.timestamp, milliseconds; epoch and clock alignment unknown',
    'receive_time': 'host monotonic ns/UTC at full HDC command return, not per-sample arrival',
    'publish_time': 'host monotonic ns in progress callback after JSONL fsync; persisted sample field is null',
    'cross_clock_latency': 'unknown; no measured device-host clock mapping',
    'mode': 'batch', 'partial_rounds_publishable': False,
}
METRIC_CONTRACT = {
    'version': CONTRACT_VERSION,
    'cpu_percent_denominator': {'status': 'unknown', 'reason': 'no version-matched implementation or independent comparison'},
    'fps_scope': {'status': 'unknown', 'reason': 'package selection does not prove frame-source ownership'},
    'network_scope': {'status': 'unknown', 'reason': 'no isolated competing-application traffic experiment'},
    'network_unit': {'status': 'unknown', 'reason': 'raw per-round values retained; not converted to byte rate'},
    'temperature_reliability': {'status': 'unverified', 'reason': 'no independent sensor comparison; constant output possible'},
}


def text_evidence(text: str, limit: int = EVIDENCE_LIMIT) -> dict:
    data = text.encode('utf-8')
    prefix = data[:limit].decode('utf-8', errors='ignore')
    return {'text': prefix, 'utf8_bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
            'truncated': len(data) > limit, 'retained_utf8_bytes': len(prefix.encode('utf-8'))}


def command_evidence(result: CommandResult, limit: int = EVIDENCE_LIMIT) -> dict:
    return {'argv': list(result.argv), 'returncode': result.returncode,
            'timed_out': result.timed_out, 'ok': result.ok,
            'stdout': text_evidence(result.stdout, limit), 'stderr': text_evidence(result.stderr, limit),
            'started_host_monotonic_ns': result.started_host_monotonic_ns,
            'received_host_monotonic_ns': result.received_host_monotonic_ns,
            'received_host_utc': result.received_host_utc,
            'transport': {'output_complete': result.output_complete and not result.timed_out,
                'output_limited': result.output_limited, 'budget_bytes': result.output_budget_bytes,
                'observed_output_bytes': result.observed_output_bytes,
                'omission_reason': result.output_omission_reason,
                'retained_stdout_bytes_sha256': result.retained_stdout_bytes_sha256,
                'retained_stderr_bytes_sha256': result.retained_stderr_bytes_sha256,
                'hash_scope': 'raw retained bytes only; text_evidence hashes returned decoded text; unobserved bytes and full original hash are unknown',
                'local_process_reaped': result.local_process_reaped}}


def _version(result, *, hdc=False):
    if result is None:
        return {'value': 'unknown', 'reason': 'client_evidence_unavailable'}
    if not result.ok:
        return {'value': 'unknown', 'reason': 'timeout' if result.timed_out else 'command_failed'}
    # A dedicated version response, not a help example or a system version.
    pattern = (r'(?im)^\s*Ver:\s*([0-9][\w.\-+]*)\s*$' if hdc else
               r'(?im)^\s*(?:(?:SP_daemon|SmartPerf)(?:\s+command-line)?\s+)?(?:version\s*[:=]?\s*|v\s*)([0-9]+(?:\.[0-9]+)+(?:[\w.\-+]*))\s*$')
    values = set(re.findall(pattern, result.stdout))
    # Retail --version may return only the numeric version.
    if not hdc and re.fullmatch(r'\s*[0-9]+(?:\.[0-9]+)+(?:[\w.\-+]*)\s*', result.stdout):
        values.add(result.stdout.strip())
    if len(values) != 1:
        return {'value': 'unknown', 'reason': 'version_response_unrecognized_or_ambiguous'}
    return {'value': values.pop(), 'reason': None}


def session_provenance(client, key, stop_event=None):
    results = {}
    reason = None
    if not hasattr(client, 'session_evidence'):
        reason = 'client_evidence_unavailable'
    else:
        try:
            results = client.session_evidence(key, stop_event=stop_event)
        except (OSError, HdcError) as exc:
            reason = f'evidence_read_failed: {exc}'
    hdc = _version(results.get('hdc_version'), hdc=True)
    sp = _version(results.get('sp_version'))
    if reason:
        hdc['reason'] = sp['reason'] = reason
    help_result = results.get('sp_help')
    help_ok = help_result is not None and help_result.ok
    text = help_result.stdout if help_ok else ''
    # Token boundaries prevent -net from being misread as -N or -n.
    flags = {flag: bool(re.search(r'(?<!\S)' + re.escape(flag) + r'(?=\s|$)', text))
             if help_ok else None for flag in ('-N', '-PKG', '-f', '-c', '-r', '-t', '-net', '-start', '-stop')}
    return {'observed_at': datetime.now(timezone.utc).isoformat(), 'hdc': hdc, 'sp_daemon': sp,
            'application_version': {'value': 'unknown', 'reason': 'no validated application-version query'},
            'capabilities': {'help_mentions': flags, 'status': 'help_clues_only' if help_ok else 'unknown',
                             'reason': None if help_ok else 'help_unavailable',
                             'incremental_flush': 'unverified', 'remote_cleanup': 'unverified'},
            'evidence': {name: command_evidence(result) for name, result in results.items()}}


def process_identity(client, key, pid, *, stop_event=None):
    base = {'pid': pid, 'token': None, 'status': 'unknown', 'reason': 'client_identity_unavailable',
            'coverage': 'post_batch_observation; not per-frame/layer identity', 'evidence': {}}
    if not hasattr(client, 'process_identity'):
        return base
    try:
        options = {} if stop_event is None else {'stop_event': stop_event}
        results = client.process_identity(key, pid, **options)
    except (OSError, HdcError) as exc:
        return {**base, 'reason': f'identity_read_failed: {exc}'}
    base['evidence'] = {name: command_evidence(result) for name, result in results.items()}
    if not all(name in results and results[name].ok for name in ('boot_id', 'proc_stat')):
        return {**base, 'reason': 'identity_command_failed_or_timeout'}
    try:
        boot = str(uuid.UUID(results['boot_id'].stdout.strip()))
        stat = results['proc_stat'].stdout.strip()
        # comm (field 2) can contain spaces and closing parentheses.
        head, tail = stat[:stat.index('(')].strip(), stat[stat.rindex(')') + 1:].split()
        ticks = tail[19]  # Linux proc stat field 22, deliberately no seconds conversion.
        if int(head) != pid or not ticks.isdecimal() or int(ticks) <= 0:
            raise ValueError('pid/start ticks invalid')
    except (ValueError, IndexError):
        return {**base, 'reason': 'identity_response_unrecognized'}
    return {**base, 'token': f'{boot}:{pid}:{ticks}', 'status': 'observed',
            'reason': None, 'boot_id': boot, 'start_ticks': ticks,
            'source': 'proc.boot_id+proc.pid.stat.field22'}
