"""Versioned, bounded label-query envelope alongside unchanged raw evidence.

The envelope is a projection for platform persistence, never a replacement for
evidence.labels. Returned-text hashes are not full original transport hashes.
"""
from __future__ import annotations

import hashlib
from .failures import classify_failure, FAILURE_CODES
from .provenance import command_evidence, text_evidence

LABEL_QUERY_CONTRACT = 'harmony-label-query-v1'
TEXT_PREFIX_BYTES = 1024
ENVELOPE_JSON_LIMIT = 65536


def _text(value, limit=128):
    return text_evidence(value, limit) if isinstance(value, str) else None


def _integer(value):
    return value if type(value) is int and -(2 ** 63) <= value < 2 ** 63 else None


def _hash(value):
    return value if (isinstance(value, str) and len(value) == 64 and
                     all(char in '0123456789abcdefABCDEF' for char in value)) else None


def _interval(start, end):
    start, end = _integer(start), _integer(end)
    valid = type(start) is int and type(end) is int and 0 <= start <= end
    return {'started_host_monotonic_ns': start, 'finished_host_monotonic_ns': end,
            'elapsed_host_duration_ns': end - start if valid else None,
            'reason': None if valid else 'host_interval_not_observed_or_invalid'}


def label_query_record(*, connect_key, state, diagnostics=None, response=None, exception=None,
                       started=None, finished=None, connection_scope=None, language_scope=None,
                       user_scope=None, cache_origin=None, cancelled=False, output_budget_bytes=None):
    """Fixed keys, bounded previews, no queries and no cache of raw responses.

    state: not_requested/skipped/returned/no_result/cache_hit. Each time span
    belongs to this call unless explicitly nested under cache_origin.
    """
    if state not in ('not_requested', 'skipped', 'returned', 'no_result', 'cache_hit'):
        raise ValueError('invalid label query state')
    evidence = command_evidence(response, TEXT_PREFIX_BYTES) if response is not None else None
    command = None
    if evidence is not None:
        digest = hashlib.sha256()
        for part in response.argv:
            digest.update(part.encode('utf-8')); digest.update(b'\0')
        command = {'argv_preview': [_text(part) for part in response.argv[:6]],
            'argv_count': len(response.argv), 'argv_sha256': digest.hexdigest(),
            'returncode': _integer(response.returncode), 'ok': response.ok, 'timed_out': response.timed_out,
            'transport': {
                'output_complete': response.output_complete and not response.timed_out and not response.output_limited,
                'output_limited': response.output_limited, 'budget_bytes': _integer(response.output_budget_bytes),
                'observed_output_bytes': _integer(response.observed_output_bytes),
                'omission_reason': _text(response.output_omission_reason, 256),
                'retained_stdout_bytes_sha256': _hash(response.retained_stdout_bytes_sha256),
                'retained_stderr_bytes_sha256': _hash(response.retained_stderr_bytes_sha256),
                'local_process_reaped': response.local_process_reaped,
                'hash_scope': evidence['transport']['hash_scope']},
            'stdout': evidence['stdout'], 'stderr': evidence['stderr'],
            'timing': _interval(response.started_host_monotonic_ns, response.received_host_monotonic_ns)}
    failure = (classify_failure(result=response, exception=exception)
               if exception is not None or (response is not None and not response.ok) else None)
    if failure is not None:
        failure = {key: failure[key] for key in ('code', 'availability', 'evidence_kind')}
        failure['reason'] = _text(str(exception) if exception is not None else
                                  diagnostics.get('reason', '') if diagnostics else '', 256)
    diagnostic = diagnostics or {}
    origin = None
    if state == 'cache_hit' and cache_origin is not None:
        attempt = cache_origin.get('attempt') or {}
        cached_failure = cache_origin.get('failure') or {}
        code = cached_failure.get('code')
        origin = {'response_sha256': _hash(diagnostic.get('response_sha256')),
                  'state': _text(cache_origin.get('state')),
                  'failure': {'code': code if code in FAILURE_CODES else 'unknown_failure'} if cached_failure else None,
                  'attempt': _interval(attempt.get('started_host_monotonic_ns'), attempt.get('finished_host_monotonic_ns')),
                  'reason': 'prior_query_only; no command or raw response in current call'}
    return {'contract_version': LABEL_QUERY_CONTRACT, 'state': state,
        'target': _text(connect_key),
        'scope': {'connection': _text(connection_scope), 'language': _text(language_scope),
                  'user': _text(user_scope), 'device_language_verified': False, 'device_user_verified': False},
        'attempt': _interval(started, finished), 'command': command, 'failure': failure,
        'diagnosis': {key: _text(diagnostic.get(key), 256)
                      for key in ('protocol', 'status', 'reason', 'parse_error')},
        'cache_origin': origin, 'cancellation_observed': bool(cancelled),
        'limits': {'query_timeout_s': 10, 'client_output_budget_bytes': _integer(output_budget_bytes),
                   'text_prefix_bytes_per_stream': TEXT_PREFIX_BYTES,
                   'envelope_json_max_bytes': ENVELOPE_JSON_LIMIT},
        'evidence': {'current_raw_response_path': 'evidence.labels' if response is not None else None,
                     'raw_response_in_current_call': response is not None,
                     'persistence': 'caller must save original evidence.labels; envelope retains previews and hashes only',
                     'hash_scope': 'returned decoded UTF-8 text unless explicitly retained raw-byte hash; original omitted bytes unknown'},
        'duration_semantics': 'attempt measures app_labels call only, excluding parsing; command timing measures HdcClient.run; neither is device-only time'}
