"""Opt-in finite complete-batch profiles; no device query or streaming claim."""
from __future__ import annotations

from .core import CaptureRequest


def profile_request(session_id, connect_key, package, *, profile='complete-10', max_batches=3):
    """Select the existing N parameter without changing CaptureRequest defaults.

    The five-round path is experimental, finite and preserves the same raw,
    validation, identity, synchronous emit and failure policies. It is not a
    five-Hz setting and does not promise a five-second publication deadline.
    """
    if profile not in ('complete-10', 'complete-5-experimental'):
        raise ValueError('select complete-10 or complete-5-experimental; no implicit streaming/N=1')
    if type(max_batches) is not int or not 1 <= max_batches <= 6:
        raise ValueError('profile max_batches must be 1..6')
    request = CaptureRequest(session_id, connect_key, package, duration_s=0,
        chunk_rounds=5 if profile == 'complete-5-experimental' else 10, max_batches=max_batches)
    request.validate()
    return request


def profile_description(profile='complete-10', max_batches=3):
    request = profile_request('description-only', 'explicit-target', 'com.example.app',
                              profile=profile, max_batches=max_batches)
    return {'profile': profile, 'rounds_per_command': request.chunk_rounds,
        'maximum_batches': max_batches, 'maximum_samples': max_batches * request.chunk_rounds,
        'experimental': profile != 'complete-10', 'default_rounds_unchanged': 10,
        'requested_frequency_control': 'not_modified', 'verified_actual_probe_rate_hz': None,
        'publication': 'whole validated batch only',
        'delivery': 'synchronous caller acknowledgement; no queue or pre-ack',
        'transport': 'caller must use the bounded HdcClient',
        'verified_live_publication_period_ms': None, 'verified_stop_bound_ms': None,
        'limits': 'N=5 is an opt-in comparison route, not continuous streaming or proven Android parity.'}


def collect_profile(adapter, session_id, connect_key, package, emit, stop_event=None, *,
                    profile='complete-10', max_batches=3, observation=None):
    """Bounded optional execution path, reusing collect without weakening gates."""
    budget = getattr(adapter.client, 'output_budget_bytes', None)
    if type(budget) is not int or not 1 <= budget <= 2 * 1024 * 1024:
        raise ValueError('profile capture requires a bounded client, maximum 2 MiB output')
    request = profile_request(session_id, connect_key, package, profile=profile, max_batches=max_batches)
    return adapter.collect(request, emit, stop_event, observation=observation)
