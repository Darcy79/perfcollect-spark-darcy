"""Explicit finite N60 ownership experiment. Never an ordinary recording route."""
from dataclasses import asdict
import re
import secrets
import threading

from .hdc import run_owned_n60
from .incremental import IncrementalRounds
from .metrics import map_round
from .stream_capture import stream_readiness


class ProbeSinkError(RuntimeError):
    pass


class ControlEvidence:
    """Control stderr is nonce scoped, bounded, and never decoded as metric data."""
    def __init__(self,nonce):
        if not re.fullmatch(r'[a-f0-9]{32}',nonce):raise ValueError('invalid nonce')
        self.nonce=nonce;self.buffer=b'';self.owner=None;self.invalid=False
        self.stop_accepted=False;self.exit=None;self.frames=0

    def feed(self,data):
        self.buffer+=data
        if len(self.buffer)>65536:raise ValueError('control line quota exceeded')
        while b'\n' in self.buffer:
            line,self.buffer=self.buffer.split(b'\n',1)
            if not line.startswith(b'PCH1 '):continue  # Raw stderr remains in spool.
            self.frames+=1
            if self.frames>16:raise ValueError('control frame quota exceeded')
            parts=line.decode('ascii').split()
            if len(parts)<3 or parts[1]!=self.nonce:self.invalid=True;continue
            kind=parts[2]
            if kind=='REFUSED':self.invalid=True;continue
            if kind not in ('READY','STOP_ACCEPTED','EXIT') or len(parts)!=(8 if kind=='EXIT' else 7):
                self.invalid=True;continue
            try:
                wrapper=int(parts[3]);wp,ws=map(int,parts[4].split(':'))
                child=int(parts[5]);cp,cs=map(int,parts[6].split(':'))
                if min(wrapper,wp,ws,child,cp,cs)<1 or child==wrapper or cp!=wrapper:raise ValueError()
                identity={'wrapper_pid':wrapper,'wrapper_ppid':wp,'wrapper_start':ws,
                    'collector_pid':child,'collector_ppid':cp,'collector_start':cs}
                if kind=='READY':
                    if self.owner is not None:raise ValueError()
                    self.owner=identity
                elif self.owner!=identity or self.exit is not None:raise ValueError()
                elif kind=='STOP_ACCEPTED':self.stop_accepted=True
                else:
                    rc=int(parts[7])
                    if not 0<=rc<=255:raise ValueError()
                    self.exit={'identity':identity,'wait_returncode':rc}
            except ValueError:self.invalid=True

    def stop_owner(self):
        return dict(self.owner) if self.owner and not self.invalid and self.exit is None else None


def execute_owned_probe(client,request,spool_directory,emit,*,apps_response,help_response,
                        authorized=False,stop_event=None,stop_after=None,transport=None,nonce=None):
    """ACK callback is synchronous: False or exception is fatal, never counted.

    Events here use a dedicated probe contract, not public capture JSONL. The
    caller may request stop externally or after N acknowledged points. Stopping
    freezes new points, keeps draining raw/control, then publishes one terminal.
    """
    if authorized is not True:raise ValueError('explicit owned N60 experiment authorization required')
    stream_readiness(request,apps_response,help_response)
    if request.rounds!=60:raise ValueError('dedicated experiment requires exactly N60')
    if stop_after is not None and (type(stop_after) is not int or not 1<=stop_after<60):
        raise ValueError('stop_after must be 1..59 acknowledged points')
    stop=stop_event if stop_event is not None else threading.Event()
    if stop.is_set():raise ValueError('probe already stopped; no transport launched')
    intent=threading.Event();nonce=nonce or secrets.token_hex(16);control=ControlEvidence(nonce)
    decoder=IncrementalRounds(max_bytes=8*1024*1024,max_round_bytes=262144)
    count=0;seq=0;last_ts=None;state={};failure=None;frozen=False;stdout_pending=b''
    def send(kind,payload):
        nonlocal seq
        event={'contract':'harmony-owned-n60-probe-v1','session_id':request.session_id,
            'event_seq':seq,'event':kind,'payload':payload}
        try:
            if emit(event) is False:raise RuntimeError('probe sink rejected event')
        except Exception as exc:raise ProbeSinkError('probe sink failed; no fake acknowledgement') from exc
        seq+=1
    def accept(item):
        nonlocal count,last_ts,frozen
        if frozen or stop.is_set():frozen=True;return
        row=item['fields']
        if row.get('ProcId')!=str(request.pid) or row.get('ProcAppName')!=request.expected_name:
            raise ValueError('exact target PID/name mismatch')
        if not all(k in row for k in ('ProcCpuUsage','pss','timestamp')):raise ValueError('missing CPU/PSS/time')
        native=map_round(row,round_index=count,package=request.expected_name,source_version='unknown',
                         include_fps=request.include_fps)
        stamp=native['ts']
        if stamp is None or (last_ts is not None and stamp<=last_ts) or count>=60:raise ValueError('invalid source time/count')
        send('sample_batch',{'validation':'passed','samples':[{'seq':count,'native':native}],
            'raw_segment_through':state.get('spool_segment'),
            'received_host_monotonic_ns':state.get('received_host_monotonic_ns'),
            'local_process_running_at_read':state.get('local_process_running_at_read')})
        count+=1;last_ts=stamp
        if stop_after==count:stop.set()
        if stop.is_set() and not (count == request.rounds and decoder.finished):
            frozen=True
    def observe(stream,data,stamp):
        nonlocal failure,frozen,stdout_pending
        send('raw_segment',{'stream':stream,'received_host_monotonic_ns':stamp,
            'reference':state['spool_segment']})
        if stream=='stderr':control.feed(data)
        else:
            # Some HDC shells merge remote stderr into local stdout. Separate
            # nonce frames by complete line, retaining original channel bytes.
            stdout_pending+=data
            lines=stdout_pending.split(b'\n');stdout_pending=lines.pop()
            if len(stdout_pending)>65536:raise ValueError('stdout line quota exceeded')
            for line in lines:
                if line.startswith(b'PCH1 '):control.feed(line+b'\n')
                elif failure is None and not frozen:
                    try:decoder.feed(line+b'\n',on_round=accept)
                    except ValueError as exc:failure=str(exc);frozen=True
        poll()
    origin='local_or_injected_transport' if transport is not None else 'device_probe'
    send('probe_start',{'rounds':60,'nonce':nonce,'automatic_restart':False,'ordinary_recording':False,
        'evidence_origin':origin})
    if stop.is_set():
        terminal = {'status':'stopped','sample_count':0,'batch_count':0,'stop_requested':True,
            'failure':None,'remote_cleanup':'unverified','local_transport_started':False,
            'ordinary_recording':False,'evidence_origin':origin}
        send('probe_end',terminal)
        return terminal

    def poll():
        nonlocal frozen
        finite_source_finished = count == request.rounds and decoder.finished
        if control.exit is not None or finite_source_finished:
            intent.clear()
        if failure is not None or (stop.is_set() and not finite_source_finished):
            frozen=True
            # Wait for initial owner receipt if stdout won the pipe scheduling.
            if (control.exit is None and not finite_source_finished
                    and (control.owner is not None or control.invalid)):
                intent.set()
    result=None
    try:
        result=(transport or run_owned_n60)(client,request,nonce,spool_directory,on_chunk=observe,
            on_chunk_state=lambda value:state.update(value),stop_intent_event=intent,on_owner=control.stop_owner,on_poll=poll)
    except (OSError,ValueError) as exc:failure=str(exc)
    if not frozen and failure is None and result is not None and result.transport_ok:
        try:
            decoder.feed(stdout_pending, on_round=accept)
            stdout_pending = b''
            decoder.finish(on_round=accept)
        except ValueError as exc:
            failure=str(exc)
    if result is not None and not result.transport_ok:
        transport_failure = result.stop_error or (
            f'HDC exited with status {result.returncode}' if result.raw_complete and result.returncode
            else result.reason or 'owned transport incomplete')
        failure = failure or transport_failure
    proof=(result is not None and result.transport_ok and control.owner is not None and not control.invalid
        and control.exit is not None and result.local_process_reaped and not control.buffer and not stdout_pending)
    active_stop = bool(result is not None and result.stop_requested and control.stop_accepted)
    natural_end = bool(proof and not control.stop_accepted and control.exit['wait_returncode'] == 0)
    proof = bool(proof and (active_stop or natural_end))
    stopped=stop.is_set()
    status = ('complete' if natural_end and count == 60 and failure is None else
              'stopped' if stopped and active_stop and proof and failure is None else 'incomplete')
    terminal={'status':status,
        'sample_count':count,'batch_count':count,'stop_requested':stopped,'failure':failure,
        'remote_cleanup':'owned_exit_observed' if proof else 'unverified',
        'owner':control.owner,'stop_accepted':control.stop_accepted,'owned_wait':control.exit,
        'raw_spool_directory':str(spool_directory),
        'control_invalid':control.invalid,'transport':asdict(result) if result is not None else None,
        'ordinary_recording':False,'evidence_origin':origin}
    send('probe_end',terminal)
    return terminal
