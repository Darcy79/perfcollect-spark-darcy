"""Native SP independently validated round delivery; no Testing dependency."""
from dataclasses import dataclass, asdict, replace
from copy import deepcopy
import base64
import hashlib
import json
import math
import re
import threading
import time

from .adapter import ADAPTER_CONTRACT, ADAPTER_ID, _metric, _target
from . import __version__
from .core import CaptureRequest, CaptureResult
from .hdc import build_pid_stream_command
from .hosted_target import host_process_snapshot
from .incremental import IncrementalRounds, IncrementalError
from .metrics import map_round
from .frame_jank import frame_interval_fields
from .pid_probe import pid_probe_plan
from .sampling_rates import metric_timing
from .failures import classify_failure


@dataclass(frozen=True)
class StreamRequest:
    session_id: str
    connect_key: str
    package: str
    pid: int
    rounds: int = 30
    process_name: str | None = None
    timeout_s: float = 90
    idle_timeout_s: float = 5
    connection_generation: str = ''
    user_selection: dict | None = None
    include_temperature: bool = False
    include_fps: bool = False
    include_network: bool = False
    include_gpu: bool = False

    @property
    def metric_options(self):
        return {key:getattr(self,key) for key in ('include_temperature','include_fps','include_network','include_gpu')}

    @property
    def expected_name(self): return self.process_name or self.package

    def validate(self):
        CaptureRequest(self.session_id, self.connect_key, self.package).validate()
        build_pid_stream_command(self.pid, self.rounds,**self.metric_options)
        if (not isinstance(self.expected_name, str) or len(self.expected_name.encode()) > 512 or
                not (self.expected_name == self.package or self.expected_name.startswith(self.package + ':')) or
                any(c.isspace() or ord(c) < 32 for c in self.expected_name)):
            raise ValueError('exact observed host or related process name required')
        if not all(isinstance(v, (int,float)) and math.isfinite(v) for v in (self.timeout_s,self.idle_timeout_s)):
            raise ValueError('finite deadlines required')
        if not 0 < self.idle_timeout_s <= self.timeout_s <= 180:
            raise ValueError('finite idle <= total <=180 seconds required')
        if not isinstance(self.connection_generation,str) or not 1 <= len(self.connection_generation.encode()) <= 128:
            raise ValueError('explicit current connection_generation required; replace on reconnect/reset')


def stream_readiness(request, apps, help_response):
    request.validate()
    plan = pid_probe_plan(apps, request.package, request.pid, help_response)
    optional_flags=('-f' if request.include_fps else '')+(' -t' if request.include_temperature else '')+(
        ' -net' if request.include_network else '')+(' -g' if request.include_gpu else '')
    for flag in optional_flags.split():
        if not re.search(r'^\s*'+re.escape(flag)+r'\s+',help_response.stdout,re.M):
            raise ValueError('requested optional flag absent from complete observed help: '+flag)
    snapshot = host_process_snapshot(apps, request.package)
    from .process_selection import validate_selection_receipt
    validate_selection_receipt(request,apps,snapshot)
    if apps.get('connect_key') != request.connect_key:
        raise ValueError('snapshot belongs to different device')
    stamp = snapshot['snapshot_received_host_monotonic_ns']
    if type(stamp) is not int or not 0 <= time.monotonic_ns()-stamp <= 30000000000:
        raise ValueError('fresh <=30s process snapshot required')
    if plan['selected_process']['name'] != request.expected_name:
        raise ValueError('selected PID/name differs from current exact process evidence')
    ps = apps['evidence']['processes']['stdout']
    if any(len(line.split())>=8 and line.split()[7].rsplit('/',1)[-1]=='SP_daemon' for line in ps.splitlines()):
        raise ValueError('existing SP_daemon observed; do not compete with another task')
    return {'status': 'probe_required', 'connect_key': request.connect_key, 'package': request.package,
        'pid': request.pid, 'process_name': request.expected_name, 'identity_probe': 'unverified',
        'incremental_flush': 'unverified', 'remote_stop': 'probe_required',
        'command_family': '-PID -c -r'+(' '+optional_flags.strip() if optional_flags.strip() else ''),
        'optional_metric_options':request.metric_options,
        'include_temperature':request.include_temperature,'target_snapshot_sha256': snapshot['process_evidence_sha256'],
        'connection_generation':request.connection_generation,'probe_rounds':5,
        'requested_window_rounds':request.rounds,'window_timeout_s':request.timeout_s,
        'help_sha256': plan['help_returned_text_sha256'], 'mini_program_attribution': 'unknown'}


class _Rejected(Exception):
    def __init__(self, code, reason): self.code, self.reason = code, reason


class _EmitFailed(Exception):
    def __init__(self, original): self.original = original


def collect_stream(adapter, request, emit, stop_event=None, *, apps_response, help_response,
                   readiness=None, allow_unverified_remote_stop=False, runner=None, _probe=False,
                   _finite_app_validation=False):
    """Emit one validated round per batch, retaining acknowledged prior rounds.

    Raw byte segments are synchronously acknowledged before parsing. Callback
    failure propagates after transport finally, with no fabricated terminal.
    """
    current = {**stream_readiness(request, apps_response, help_response),
               'output_budget_bytes':adapter.client.output_budget_bytes,'idle_timeout_s':request.idle_timeout_s,
               'backend_executable':str(adapter.client.executable),'physical_device_identity':'unverified'}
    capture_mode='finite_app_validation' if _finite_app_validation else 'finite_probe' if _probe else 'qualified_stream'
    stop = stop_event if stop_event is not None else threading.Event()
    seq = count = segments = 0; last_ts = origin = None; seen = {}; arrivals = []; observations=[]; raw_observations=[]; transport_started = False
    decoder = IncrementalRounds(max_bytes=adapter.client.output_budget_bytes, max_round_bytes=262144)
    command = build_pid_stream_command(request.pid, request.rounds,**request.metric_options)
    def send(kind, payload):
        nonlocal seq
        event = {'contract_version': ADAPTER_CONTRACT, 'session_id': request.session_id, 'platform': 'harmonyos',
            'adapter_id': ADAPTER_ID, 'adapter_version': __version__, 'event_seq': seq, 'event': kind, 'payload': deepcopy(payload)}
        if len(json.dumps(event,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()) > 8*1024*1024:
            raise ValueError('event budget exceeded')
        try:
            if emit(event) is False: raise RuntimeError('emit rejected stream event')
        except BaseException as exc: raise _EmitFailed(exc) from exc
        seq += 1
    def end(status, reason, code=None, transport=None):
        result = CaptureResult(status, reason, count, count)
        payload = {**asdict(result), 'stream_mode': 'independent_validated_rounds',
            'capture_mode':capture_mode,
            'capture_route':'finite_app_window' if _finite_app_validation else capture_mode,
            'remote_cleanup': 'unverified', 'remote_stop': 'probe_required',
            'platform_storage_completed': 'caller-owned synchronous acknowledgement',
            'local_transport_started': transport_started,
            'local_transport_finally_unwound': transport_started, 'readiness': current,
            'observed_round_arrivals_host_ns': arrivals}
        payload.update({'round_observations':observations,'raw_segment_observations':raw_observations})
        if code: payload['failure'] = {'code':code,'reason':reason,'semantic_status':'unverified'}
        if transport is not None:
            payload['transport'] = {k:v for k,v in asdict(transport).items() if k not in ('stdout','stderr')}
        send('session_end',payload)
        return result
    try:
        send('session_info', {'capture_request':asdict(request), 'readiness':current,
            'capture_mode':capture_mode,
            'capture_route':'finite_app_window' if _finite_app_validation else capture_mode,
            'notice':f'有限采集窗口：最多{request.rounds}点，总超时{request.timeout_s:g}秒；实际采样节奏以返回证据为准。',
            'temperature_request':{'enabled':request.include_temperature,'scope':'device',
                'combination_validation':'unverified','missing_policy':'null with source reason; CPU/PSS unaffected'},
            'optional_metric_request':{'temperature':request.include_temperature,'fps':request.include_fps,
                'network':request.include_network,'gpu':request.include_gpu,'combination_validation':'unverified',
                'fps_scope':'unknown; package is not render ownership proof',
                'network_unit_scope_window':'device bytes/s as reported; source rate window unverified',
                'gpu_unit':'gpuLoad in %, gpuFrequency in Hz; gpuPss remains separate process memory'},
            'finite_window':{'requested_rounds':request.rounds,'timeout_s':request.timeout_s,
                'duration_claim':'round count only; not a fixed 1Hz or exact wall duration',
                'stop_scope':'local cooperative cancellation; remote cleanup unverified'},
            'user_selection':deepcopy(request.user_selection),
            'stream_mode':'independent_validated_rounds', 'command':command,
            'admission':'PID/name + strict source time + contiguous native fields + next order:0 or finish marker',
            'window_failure_policy':'retain acknowledged rounds; reject incomplete or invalid current round',
            'mini_program_attribution':'unknown', 'remote_cleanup':'unverified'})
        if stop.is_set(): return end('cancelled','stop requested before launch','cancelled')
        if not (_probe or _finite_app_validation):
            valid = readiness and all(readiness.get(k)==current[k] for k in ('connect_key','package','pid','process_name','command_family','help_sha256',
                'connection_generation','probe_rounds','output_budget_bytes','idle_timeout_s','requested_window_rounds','window_timeout_s','backend_executable'))
            stamp = readiness.get('observed_host_monotonic_ns') if readiness else None
            valid = valid and type(stamp) is int and 0 <= time.monotonic_ns()-stamp <= 30000000000
            if not valid or readiness.get('status') != 'ready_for_finite_stream':
                return end('failed','native PID/flush probe required before device streaming','probe_required')
            if not allow_unverified_remote_stop and readiness.get('remote_stop') != 'verified':
                return end('failed','remote cancellation unverified; explicit finite-window acceptance required','probe_required')
            current.update({'status':'ready_for_finite_stream','incremental_flush':readiness['incremental_flush'],
                'probe_evidence_observed_host_monotonic_ns':readiness['observed_host_monotonic_ns']})
        send('diagnostic',{'stage':'stream_admission','readiness':current,
            'authorized_probe':_probe,'finite_app_validation':_finite_app_validation,
            'allow_unverified_remote_stop':allow_unverified_remote_stop or _finite_app_validation})
        received_stamp = None
        process_state = {}
        def accept(item):
            nonlocal count,last_ts,origin
            if stop.is_set(): raise _Rejected('cancelled','stop requested; current unacknowledged round held')
            row = item['fields']
            if row.get('ProcId') != str(request.pid) or row.get('ProcAppName') != request.expected_name:
                raise _Rejected('target_mismatch','reported PID/name differs; no ChildProc substitution')
            if not all(k in row for k in ('ProcCpuUsage','pss','timestamp')):
                raise _Rejected('target_unresolved','native PID CPU/memory response schema incomplete')
            native = map_round(row, round_index=count, package=request.expected_name, source_version='unknown',
                               source_version_reason='no version-matched stream implementation observed', include_fps=request.include_fps)
            stamp = native['ts']
            if stamp is None or (last_ts is not None and stamp <= last_ts):
                raise _Rejected('invalid_batch','source timestamp missing or not strictly increasing')
            if count >= request.rounds: raise _Rejected('invalid_batch','more independent rounds than requested')
            if origin is None: origin = stamp
            target = _target(request,native)
            batch = f'{request.session_id}:round:{count}'
            sample = {'sample_id':batch+':sample:0','seq':count,'index':0,'target':target,
                'source_timestamp':{'value':stamp,'unit':'ms','clock_domain':'SP_daemon_timestamp_epoch_unverified'},
                'metrics':{k:_metric(v,k) for k,v in native['metrics'].items()},
                'metric_timing':metric_timing(native['metrics'],stamp,seen),'native':native,
                'hosted_target':{'mini_program_attribution':'unknown','mini_program_render_target':None,
                                'user_selection':deepcopy(request.user_selection),
                                'collection_scope':'explicit process; per-metric scopes unchanged'}}
            if request.include_fps and not _probe and runner is None:
                sample.update(frame_interval_fields(sample['metrics']))
            observation={'round_index':count,'received_host_monotonic_ns':received_stamp,
                'boundary':'finish_marker' if decoder.finished else 'next_round_start',
                'local_process_running_at_read':process_state.get('local_process_running_at_read'),
                'raw_segment_id':segments-1}
            send('sample_batch',{'batch_id':batch,'validation':'passed','samples':[sample],'round_observation':observation,
                'stream_mode':'independent_validated_rounds','host_received_monotonic_ns':received_stamp,
                'raw_evidence':{'command':command,'raw_segment_ids_through':segments-1,
                    'policy':'acknowledged base64 raw segments precede parse; segment may span multiple rounds'}})
            count += 1; last_ts = stamp; arrivals.append(received_stamp);observations.append(observation)
        def observe(stream,data,stamp):
            nonlocal segments,received_stamp
            if segments >= 4096: raise _Rejected('output_budget_exceeded','raw segment count exceeds finite window budget')
            send('diagnostic',{'stage':'stream_raw_segment','segment_id':segments,'stream':stream,
                'bytes':len(data),'base64':base64.b64encode(data).decode('ascii'),
                'sha256':hashlib.sha256(data).hexdigest(),'received_host_monotonic_ns':stamp})
            segments += 1; received_stamp = stamp
            raw_observations.append({'segment_id':segments-1,'stream':stream,'bytes':len(data),
                'received_host_monotonic_ns':stamp,**process_state})
            if stop.is_set(): raise _Rejected('cancelled','stop requested after raw acknowledgement')
            if stream == 'stdout': decoder.feed(data,on_round=accept)
        try:
            transport_started = True
            transport = adapter.client.stream_pid(request.connect_key,request.pid,request.rounds,
                on_chunk=observe,stop_event=stop,timeout_s=request.timeout_s,idle_timeout_s=request.idle_timeout_s,runner=runner,
                on_chunk_state=lambda state:process_state.update(state),
                **(request.metric_options if any((request.include_temperature,request.include_fps,
                    request.include_network,request.include_gpu)) else {}))
            if stop.is_set(): return end('cancelled','stop requested; acknowledged rounds retained','cancelled',transport)
            if not transport.ok:
                return end('failed',transport.output_omission_reason or 'native transport failed',
                    classify_failure(result=transport)['code'],transport)
            decoder.finish(on_round=accept)
            if count != request.rounds: raise _Rejected('invalid_batch','stream window round count differs')
            return end('complete','finite stream window finished',transport=transport)
        except _Rejected as exc:
            decoder.cancel()
            return end('cancelled' if exc.code=='cancelled' else 'failed',exc.reason,exc.code)
        except OSError as exc:
            decoder.cancel(); return end('failed',str(exc),classify_failure(exception=exc)['code'])
        except ValueError as exc:
            decoder.cancel(); return end('failed',str(exc),'invalid_batch')
    except _EmitFailed as exc:
        raise exc.original


def _probe_decision(state, terminal):
    """Compute before terminal delivery; return only after its acknowledgement."""
    observations=terminal.get('round_observations',[])
    times=[item['received_host_monotonic_ns'] for item in observations]
    nonterminal=[item for item in observations if item['boundary']=='next_round_start']
    timed=[item['received_host_monotonic_ns'] for item in nonterminal]
    gaps=[b-a for a,b in zip(timed,timed[1:])]
    first_before_exit=bool(observations and observations[0]['local_process_running_at_read'] is True)
    flush=(len(observations)==5 and len(nonterminal)==4 and all(type(t) is int for t in timed)
        and len({item['raw_segment_id'] for item in nonterminal})==4 and all(gap>=100000000 for gap in gaps)
        and first_before_exit and observations[-1]['boundary']=='finish_marker')
    exit_time=terminal.get('transport',{}).get('process_exit_observed_host_monotonic_ns')
    tail_ms=(exit_time-times[-1])/1e6 if times and type(exit_time) is int and exit_time>=times[-1] else None
    return {**state,'status':'ready_for_finite_stream' if terminal['status']=='complete' and flush else 'probe_required',
        'identity_probe':'observed' if terminal['sample_count']==5 else 'failed_or_incomplete',
        'incremental_flush':'observed_finite_probe_arrivals' if flush else 'unverified',
        'remote_stop':'probe_required','observed_host_monotonic_ns':time.monotonic_ns(),
        'probe_result':{key:terminal[key] for key in ('status','reason','sample_count','batch_count')},'round_arrivals_host_ns':times,
        'round_observations':observations,'raw_segment_observations':terminal.get('raw_segment_observations',[]),
        'first_round_before_local_command_exit':first_before_exit,
        'last_boundary_to_local_exit_observation_ms':tail_ms,
        'delivery_check':'four nonterminal boundaries in distinct raw reads spaced >=100ms; final finish may share last read',
        'limits':'Observed local delivery shape including caller backpressure; not proof of device flush origin, 1Hz or remote cancellation.'}


def probe_stream(adapter, request, emit, stop_event=None, *, apps_response, help_response,
                 authorized=False, runner=None):
    """Explicit finite probe; final decision is included in its one terminal."""
    state = {**stream_readiness(request,apps_response,help_response),'output_budget_bytes':adapter.client.output_budget_bytes,
             'idle_timeout_s':request.idle_timeout_s,'backend_executable':str(adapter.client.executable),'physical_device_identity':'unverified'}
    if authorized is not True: return state
    probe = replace(request,rounds=5)
    acknowledged_decision = None
    def forward(event):
        nonlocal acknowledged_decision
        outgoing = event
        if event['event']=='session_end':
            outgoing=deepcopy(event)
            outgoing['payload']['probe_readiness']=_probe_decision(state,outgoing['payload'])
        ack=emit(outgoing)
        if ack is not False and outgoing['event']=='session_end':
            acknowledged_decision=deepcopy(outgoing['payload']['probe_readiness'])
        return ack
    collect_stream(adapter,probe,forward,stop_event,apps_response=apps_response,
        help_response=help_response,runner=runner,_probe=True)
    if acknowledged_decision is None:
        raise RuntimeError('probe returned without an acknowledged terminal decision')
    return acknowledged_decision
