"""Local recording lifecycle primitives, not a device recording executor.

No SP command is launched here. Owner-scoped remote stop and spool evidence
must exist before replacing the finite App validation route.
"""
from copy import deepcopy
from dataclasses import asdict,dataclass
import math
import threading
import time

from .raw_spool import (DEFAULT_SPOOL_INDEX_BYTES, DEFAULT_SPOOL_SEGMENTS,
                        MAX_SPOOL_INDEX_BYTES, MAX_SPOOL_RAW_BYTES, MAX_SPOOL_SEGMENTS,
                        validate_spool_limits)

_MAX_RECORDING_DURATION_S = 7200
_MAX_RECORDING_SAMPLES = 10800


@dataclass(frozen=True)
class RecordingLimits:
    max_duration_s: float = 300
    max_samples: int = 300
    max_raw_bytes: int = 8*1024*1024
    idle_timeout_s: float = 5
    max_segments: int = DEFAULT_SPOOL_SEGMENTS
    max_index_bytes: int = DEFAULT_SPOOL_INDEX_BYTES

    def validate(self):
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v)
               for v in (self.max_duration_s,self.idle_timeout_s)):
            raise ValueError('finite recording deadlines required')
        if not 0<self.idle_timeout_s<=self.max_duration_s<=_MAX_RECORDING_DURATION_S:
            raise ValueError('idle <= recording duration <=7200s required')
        if type(self.max_samples) is not int or not 1<=self.max_samples<=_MAX_RECORDING_SAMPLES:
            raise ValueError('recording sample cap must be 1..10800')
        validate_spool_limits(self.max_raw_bytes, self.max_segments, self.max_index_bytes)


APP_RECORDING_LIMITS = RecordingLimits(
    max_duration_s=_MAX_RECORDING_DURATION_S, max_samples=_MAX_RECORDING_SAMPLES,
    max_raw_bytes=MAX_SPOOL_RAW_BYTES, idle_timeout_s=10,
    max_segments=MAX_SPOOL_SEGMENTS, max_index_bytes=MAX_SPOOL_INDEX_BYTES)


def manual_recording_plan(request, limits=None):
    """Expose limits/blockers without constructing a larger N or retry loop."""
    request.validate();limits=limits or RecordingLimits();limits.validate()
    return {'format':'harmony-manual-recording-plan-v1','status':'probe_required',
        'device_execution_enabled':False,'target_request':asdict(request),'limits':asdict(limits),
        'short_test_route':'collect_app_window','automatic_window_restart':False,
        'memory_unit_policy':{'source_unit':'kB','bytes_per_unit':None,
            'normalization':'unverified; no implicit 1000/1024 conversion'},
        'remote_cleanup':'unverified','commands':[],
        'required_evidence':['collector_pid_and_start_identity_not_target_pid',
            'owner_scoped_stop_and_exit_receipt','single_transport_beyond_30_points',
            'bounded_raw_spool_with_durable_ack'],
        'forbidden_cleanup':['global SP_daemon -stop','SP_daemon -clear','pkill','killall'],
        'limit_semantics':'local cooperative safety caps, not a requested N or verified device recording capability'}


class RecordingLimitReached(RuntimeError):
    pass


class RecordingLifecycle:
    """Wrap synchronous ACKs; only a supplied session Event is stopped.

    Caller drives poll() from its owned transport loop. This object never
    creates a worker, closes a shared connection, or emits a terminal itself.
    """
    def __init__(self,session_id,*,limits=None,stop_event=None,clock_ns=time.monotonic_ns):
        if not isinstance(session_id,str) or not session_id:raise ValueError('session ID required')
        self.limits=limits or RecordingLimits();self.limits.validate()
        self.session_id=session_id;self.stop_event=stop_event if stop_event is not None else threading.Event()
        self.clock=clock_ns;self.state='prepared';self.started=None;self.last_raw=None
        self.sample_count=0;self.raw_bytes=0;self.last_event_seq=-1;self.stop_reason=None;self.source_terminal=None

    def begin(self):
        if self.state!='prepared':raise ValueError('one local lifecycle per session')
        self.started=self.last_raw=self.clock();self.state='recording'

    def request_stop(self,reason='user_stop'):
        if reason not in ('user_stop','max_duration','max_samples','raw_budget','idle_timeout','device_disconnected','sink_failure'):
            raise ValueError('unknown recording stop reason')
        if self.state in ('ended','sink_failed'):return
        if self.stop_reason is None:self.stop_reason=reason
        self.stop_event.set();self.state='stopping'

    def poll(self):
        if self.state!='recording':return
        now=self.clock()
        if now-self.started>=self.limits.max_duration_s*1e9:self.request_stop('max_duration')
        elif now-self.last_raw>=self.limits.idle_timeout_s*1e9:self.request_stop('idle_timeout')

    def forward(self,event,emit):
        if self.state not in ('recording','stopping'):raise ValueError('lifecycle not active')
        if event.get('session_id')!=self.session_id or type(event.get('event_seq')) is not int or event['event_seq']!=self.last_event_seq+1:
            raise ValueError('foreign or out-of-order event; no other session stopped')
        self.poll();kind=event['event'];payload=event['payload'];raw=0
        if kind=='diagnostic' and payload.get('stage')=='stream_raw_segment':
            raw=payload.get('bytes')
            if type(raw) is not int or raw<0:raise ValueError('raw byte count required')
            if self.raw_bytes+raw>self.limits.max_raw_bytes:
                self.request_stop('raw_budget');raise RecordingLimitReached('raw quota before ACK')
        if kind=='sample_batch':
            samples=payload.get('samples',[])
            if payload.get('validation')!='passed' or len(samples)!=1 or samples[0].get('seq')!=self.sample_count:
                raise ValueError('one validated ordered point per ACK required')
            if self.stop_event.is_set() or self.sample_count>=self.limits.max_samples:
                raise RecordingLimitReached('new point held after stop/limit')
        if kind=='session_end' and (payload.get('sample_count')!=self.sample_count or payload.get('batch_count')!=self.sample_count):
            raise ValueError('terminal differs from acknowledged point count')
        try:
            ack=emit(event)
            if ack is False:raise RuntimeError('recording sink rejected event')
        except BaseException:
            self.request_stop('sink_failure');self.state='sink_failed';raise
        self.last_event_seq=event['event_seq']
        if raw:self.raw_bytes+=raw;self.last_raw=self.clock()
        if kind=='sample_batch':
            self.sample_count+=1
            if self.sample_count>=self.limits.max_samples:self.request_stop('max_samples')
        if kind=='session_end':
            self.source_terminal=deepcopy(payload);self.state='ended'
        return ack

    def snapshot(self):
        return {'state':self.state,'session_id':self.session_id,'acknowledged_samples':self.sample_count,
            'acknowledged_raw_bytes':self.raw_bytes,'stop_reason':self.stop_reason,
            'source_terminal':deepcopy(self.source_terminal),'remote_cleanup':'unverified',
            'termination_kind':self.stop_reason or ('source_ended' if self.state=='ended' else None),
            'device_recording_capability':'probe_required'}
