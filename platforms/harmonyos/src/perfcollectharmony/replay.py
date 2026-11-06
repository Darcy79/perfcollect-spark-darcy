"""Offline single-batch replay of an existing raw response, no device access."""
from __future__ import annotations

from .adapter import HarmonyAdapter
from .core import CaptureRequest, CaptureHooks
from .hdc import CommandResult
from .parser import parse_rounds
from .provenance import session_provenance, process_identity


def replay_raw(text: str, package: str, session_id: str, emit, stop_event=None):
    rounds = len(parse_rounds(text))
    if not 1 <= rounds <= 10:
        raise ValueError('replay expects an existing complete 1..10-round batch, not fabricated padding')
    class ReplayClient:
        def shell(self, key, command, timeout_s=15):
            return CommandResult(('offline-replay',),0,text,'')
    hooks = CaptureHooks(read_device=lambda c,k:{'model':'unknown','os':'unknown'},
        provenance=lambda c,k,s: session_provenance(object(),k,s),
        identity=lambda c,k,p: process_identity(object(),k,p),
        read_chunk=lambda c,k,p,n: ('offline replay; not an original acquisition command',
                                  CommandResult(('offline-replay',),0,text,'')))
    def labelled(event):
        event['execution'] = 'offline_replay'
        event['replay_evidence_limits'] = {'original_transport_returncode':'unknown',
            'original_acquisition_command':'see source fixture provenance, not replay validation round count',
            'host_receipt_observation':'unavailable'}
        return emit(event)
    request = CaptureRequest(session_id,'offline-fixture-not-device-id',package,duration_s=0,
                             chunk_rounds=rounds,max_batches=1)
    return HarmonyAdapter(ReplayClient(),hooks=hooks).collect(request,labelled,stop_event)
