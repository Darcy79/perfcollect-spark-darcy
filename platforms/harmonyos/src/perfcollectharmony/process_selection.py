"""Explicit user process selection; no background discovery or mini ownership inference."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import time
import uuid
import math
import threading

from .hosted_target import host_process_snapshot, HostedLifecycle
from .pid_probe import pid_probe_plan, evaluate_pid_probe
from .core import parse_complete_chunk
from .metrics import map_round
from .hdc import HdcError

CONTRACT = 'harmony-user-process-v1'


def _fresh(stamp, now):
    if type(stamp) is not int or not 0 <= now-stamp <= 30_000_000_000:
        raise ValueError('fresh <=30s evidence required')


def _snapshot(apps, package, key, generation, now):
    if apps.get('connect_key') != key or not isinstance(generation,str) or not 1 <= len(generation.encode()) <= 128:
        raise ValueError('matching device and explicit connection generation required')
    result=host_process_snapshot(apps,package)
    if result['status']!='observed':raise ValueError(result['reason'])
    _fresh(result['snapshot_received_host_monotonic_ns'],now)
    return result


def available_instance(results, pid, now):
    """Keep usable stat ticks even when boot_id is denied; never invent a token."""
    result={'pid':pid,'start_ticks':None,'boot_id':None,'status':'unknown',
            'reason':'instance_not_supplied','coverage':'preflight_only; not continuous'}
    if not results:return result
    stat=results.get('proc_stat')
    if stat is None or not stat.ok:return {**result,'reason':'proc_stat_unavailable'}
    _fresh(stat.received_host_monotonic_ns,now)
    try:
        head=stat.stdout[:stat.stdout.index('(')].strip()
        ticks=stat.stdout[stat.stdout.rindex(')')+1:].split()[19]
        if int(head)!=pid or not ticks.isdecimal() or int(ticks)<=0:raise ValueError()
    except (ValueError,IndexError):return {**result,'reason':'proc_stat_unrecognized'}
    result.update(start_ticks=ticks,status='partial',reason='boot_id_unavailable')
    boot=results.get('boot_id')
    if boot is not None and boot.ok:
        _fresh(boot.received_host_monotonic_ns,now)
        try:result.update(boot_id=str(uuid.UUID(boot.stdout.strip())),status='observed',reason=None)
        except ValueError:pass
    return result


def process_candidates(apps, package, *, connect_key, connection_generation, snapshots=(), now_ns=None):
    """Project one fresh ps plus at most 8 explicit N1 snapshots. No device calls."""
    now=time.monotonic_ns() if now_ns is None else now_ns
    snapshot=_snapshot(apps,package,connect_key,connection_generation,now)
    if not isinstance(snapshots,(list,tuple)) or len(snapshots)>8:
        raise ValueError('at most 8 explicit snapshots per projection')
    by_pid={}
    for item in snapshots:
        if item['pid'] in by_pid:raise ValueError('duplicate snapshot PID')
        if (item['connect_key'],item['connection_generation'],item['host_package'])!=(connect_key,connection_generation,package):
            raise ValueError('snapshot scope differs')
        _fresh(item['observed_host_monotonic_ns'],now)
        by_pid[item['pid']]=item
    rows=[]
    for row in snapshot['related_processes']:
        item=by_pid.get(row['pid'])
        if item is not None and item['process_name']!=row['name']:raise ValueError('snapshot name differs')
        rows.append({**row,'metrics':deepcopy(item['metrics']) if item else {
            key:{'value':None,'unit':unit,'scope':'process','reason_code':'snapshot_not_requested'}
            for key,unit in (('cpu_process_pct','%'),('mem_pss_kb','kB'))},
            'snapshot_status':item['status'] if item else 'not_requested',
            'snapshot_reason':item.get('reason') if item else 'snapshot_not_requested',
            'observed_host_monotonic_ns':item['observed_host_monotonic_ns'] if item else None,
            'source_timestamp_ms':item.get('source_timestamp_ms') if item else None})
    return {'contract_version':CONTRACT,'host_package':package,'connect_key':connect_key,
        'connection_generation':connection_generation,'candidates':rows,
        'process_evidence_sha256':snapshot['process_evidence_sha256'],
        'snapshot_received_host_monotonic_ns':snapshot['snapshot_received_host_monotonic_ns'],
        'mini_program_attribution':'not_automatically_verified','fps_render_target':'probe_required',
        'refresh_policy':'explicit caller action only; no background SP polling'}


def probe_process_snapshot(adapter, apps, package, pid, process_name, help_response, *,
                           connect_key, connection_generation, record_raw=None, authorized=False,
                           timeout_s=15.0, stop_event=None):
    """At most one N1 command, <=15s and <=256KiB; raw ack before parsing."""
    _snapshot(apps,package,connect_key,connection_generation,time.monotonic_ns())
    plan=pid_probe_plan(apps,package,pid,help_response,rounds=1)
    if plan['selected_process']['name']!=process_name:raise ValueError('exact PID/name required')
    if authorized is not True:return plan
    if not callable(record_raw):raise ValueError('raw evidence acknowledgement callback required')
    ps=apps['evidence']['processes']['stdout']
    if any(len(p.split())>=8 and p.split()[7].rsplit('/',1)[-1]=='SP_daemon' for p in ps.splitlines()):
        raise ValueError('existing SP_daemon observed; do not compete')
    started=time.monotonic_ns()
    try:
        response=(adapter.client.probe_pid(connect_key,pid) if timeout_s==15.0 and stop_event is None else
                  adapter.client.probe_pid(connect_key,pid,timeout_s=timeout_s,stop_event=stop_event))
    except (OSError,HdcError) as exc:
        observed=time.monotonic_ns()
        error={'type':type(exc).__name__,'message':str(exc)}
        if record_raw({'contract_version':CONTRACT,'connect_key':connect_key,
                'connection_generation':connection_generation,'pid':pid,'process_name':process_name,
                'response':None,'transport_error':error,'started_host_monotonic_ns':started,
                'observed_host_monotonic_ns':observed}) is False:
            raise RuntimeError('raw snapshot evidence rejected')
        return {'contract_version':CONTRACT,'host_package':package,'pid':pid,'process_name':process_name,
            'connect_key':connect_key,'connection_generation':connection_generation,
            'status':'rejected','reason':'transport_exception','transport_error':error,
            'metrics':{key:{'value':None,'unit':unit,'scope':'process','reason_code':'transport_exception'}
                       for key,unit in (('cpu_process_pct','%'),('mem_pss_kb','kB'))},
            'source_timestamp_ms':None,'started_host_monotonic_ns':started,
            'observed_host_monotonic_ns':observed,'duration_ms':(observed-started)/1e6,
            'raw_stdout_sha256':None,'transport_complete':False,'remote_cleanup':'unverified',
            'mini_program_attribution':'not_automatically_verified','fps_render_target':'probe_required'}
    observed=time.monotonic_ns()
    if record_raw({'contract_version':CONTRACT,'connect_key':connect_key,
            'connection_generation':connection_generation,'pid':pid,'process_name':process_name,
            'response':asdict(response)}) is False:raise RuntimeError('raw snapshot evidence rejected')
    checked=evaluate_pid_probe(response,pid=pid,process_name=process_name,rounds=1)
    metrics={key:{'value':None,'unit':unit,'scope':'process','reason_code':checked['reason']}
             for key,unit in (('cpu_process_pct','%'),('mem_pss_kb','kB'))}
    stamp=None
    if checked['status']=='identity_consistent_probe_evidence_only':
        row=parse_complete_chunk(response,1)[0]
        mapped=map_round(row,round_index=0,package=process_name,source_version='unknown',
                         source_version_reason='snapshot implementation version unverified')
        metrics={key:mapped['metrics'][key] for key in metrics};stamp=mapped['ts']
    return {'contract_version':CONTRACT,'host_package':package,'pid':pid,'process_name':process_name,
        'connect_key':connect_key,'connection_generation':connection_generation,
        'status':checked['status'],'reason':checked['reason'],'metrics':metrics,'source_timestamp_ms':stamp,
        'started_host_monotonic_ns':started,'observed_host_monotonic_ns':observed,
        'duration_ms':(observed-started)/1e6,'raw_stdout_sha256':hashlib.sha256(response.stdout.encode()).hexdigest(),
        'transport_complete':response.ok and response.output_complete and not response.output_limited,
        'remote_cleanup':'unverified',
        'mini_program_attribution':'not_automatically_verified','fps_render_target':'probe_required'}


def observe_process_candidates(adapter, apps, package, help_response, *, connect_key,
        connection_generation, record_raw=None, authorized=False, stop_event=None,
        total_timeout_s=20.0, per_pid_timeout_s=5.0, max_candidates=8, on_progress=None):
    """One sequential finite pass over the observed list; never a background poll.

    Timing budget covers command scheduling/transport. Synchronous caller raw
    persistence/progress callbacks must return promptly and cannot be preempted.
    """
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v)
           for v in (total_timeout_s,per_pid_timeout_s)) or not 0 < per_pid_timeout_s <= 15 or not 0 < total_timeout_s <= 25:
        raise ValueError('finite total <=25s and per PID <=15s required')
    if type(max_candidates) is not int or not 1 <= max_candidates <= 8:
        raise ValueError('candidate command count must be 1..8')
    if on_progress is not None and not callable(on_progress):
        raise ValueError('progress callback must be callable')
    started=time.monotonic_ns()
    projection=process_candidates(apps,package,connect_key=connect_key,connection_generation=connection_generation)
    rows=projection['candidates']
    # Validate observed help and all planned targets before any device call.
    plans=[pid_probe_plan(apps,package,row['pid'],help_response,rounds=1) for row in rows[:max_candidates]]
    budget={'total_timeout_s':total_timeout_s,'per_pid_timeout_s':per_pid_timeout_s,
        'max_candidates':max_candidates,'max_commands':len(plans),
        'max_retained_raw_bytes':len(plans)*262144,'order':'observed ps order; no process-name blacklist',
        'callback_limit':'synchronous caller callbacks cannot be preempted'}
    if authorized is not True:
        return {**projection,'status':'plan_only','execution':'plan_only','observation_budget':budget,
            'commands':[p['command'] for p in plans],'recommended_pid':None,
            'recommendation':{'status':'unavailable','reason':'observation_not_authorized'}}
    if not callable(record_raw):raise ValueError('raw evidence acknowledgement callback required')
    stop=stop_event if stop_event is not None else threading.Event()
    deadline=started+int(total_timeout_s*1e9);attempted=0;halt=None
    for index,row in enumerate(rows):
        reason=halt
        if stop.is_set():reason='cancelled'
        remaining=(deadline-time.monotonic_ns())/1e9
        if reason is None and remaining<=0:reason='total_budget_exhausted'
        if reason is None and index>=max_candidates:reason='candidate_limit_exceeded'
        if reason is None:
            try:_fresh(projection['snapshot_received_host_monotonic_ns'],time.monotonic_ns())
            except ValueError:reason='process_snapshot_expired'
        if reason is not None:
            row.update(snapshot_status='not_observed',snapshot_reason=reason)
            for metric in row['metrics'].values():metric['reason_code']=reason
            continue
        item=probe_process_snapshot(adapter,apps,package,row['pid'],row['name'],help_response,
            connect_key=connect_key,connection_generation=connection_generation,record_raw=record_raw,
            authorized=True,timeout_s=min(per_pid_timeout_s,remaining),stop_event=stop)
        attempted+=1
        row.update(metrics=deepcopy(item['metrics']),snapshot_status=item['status'],snapshot_reason=item['reason'],
            observed_host_monotonic_ns=item['observed_host_monotonic_ns'],source_timestamp_ms=item['source_timestamp_ms'],
            duration_ms=item['duration_ms'])
        if stop.is_set():halt='cancelled'
        elif not item['transport_complete']:halt='previous_probe_incomplete_remote_state_unknown'
        elif item['status']=='rejected':halt='previous_pid_probe_rejected'
        if on_progress is not None and on_progress(deepcopy(row)) is False:
            raise RuntimeError('candidate progress rejected')
    usable=[r for r in rows if r['snapshot_status']=='identity_consistent_probe_evidence_only'
            and all(r['metrics'][key]['value'] is not None for key in ('cpu_process_pct','mem_pss_kb'))]
    active=[r for r in usable if isinstance(r['metrics']['cpu_process_pct']['value'],(int,float))
            and math.isfinite(r['metrics']['cpu_process_pct']['value']) and r['metrics']['cpu_process_pct']['value']>0]
    top=max((r['metrics']['cpu_process_pct']['value'] for r in active),default=None)
    leaders=[r['pid'] for r in active if r['metrics']['cpu_process_pct']['value']==top]
    recommendation={'status':'heuristic' if len(leaders)==1 else 'unavailable',
        'reason':'highest_positive_observed_cpu' if len(leaders)==1 else 'tied_activity' if leaders else 'no_positive_complete_observation',
        'candidate_pids':leaders,'basis_metric':'cpu_process_pct','basis_value':top,
        'observed_complete_candidates':len(usable),'total_candidates':len(rows),
        'scope':'sequential non-simultaneous process snapshots; not mini-program ownership',
        'limitations':'unobserved candidates may be more active; values/CPU denominator unverified; user may choose any candidate'}
    observed=time.monotonic_ns()
    return {**projection,'status':'cancelled' if stop.is_set() else 'complete' if len(usable)==len(rows) else 'partial',
        'execution':'finite_candidate_observation','started_host_monotonic_ns':started,
        'observed_host_monotonic_ns':observed,'duration_ms':(observed-started)/1e6,
        'attempted_commands':attempted,'observation_budget':budget,'remote_cleanup':'unverified',
        'recommended_pid':leaders[0] if len(leaders)==1 else None,'recommendation':recommendation,
        'refresh_policy':'one pass per explicit scene entry/refresh; no recurring background loop'}


def select_user_process(apps, package, pid, process_name, *, connect_key, connection_generation,
                        scene_note=None, identity_results=None):
    now=time.monotonic_ns();snapshot=_snapshot(apps,package,connect_key,connection_generation,now)
    HostedLifecycle._check_ref(scene_note)
    if type(pid) is not int or not any(r['pid']==pid and r['name']==process_name for r in snapshot['related_processes']):
        raise ValueError('explicit observed PID and exact process name required')
    return {'contract_version':CONTRACT,'selection_mode':'user_selected_process','host_package':package,
        'connect_key':connect_key,'connection_generation':connection_generation,'pid':pid,'process_name':process_name,
        'scene_note':scene_note,'scene_note_source':'caller_annotation',
        'mini_program_attribution':'not_automatically_verified','fps_render_target':'probe_required',
        'selected_snapshot_host_ns':snapshot['snapshot_received_host_monotonic_ns'],
        'selected_snapshot_sha256':snapshot['process_evidence_sha256'],
        'instance':available_instance(identity_results,pid,now)}


def prepare_user_stream(selection, session_id, apps, *, identity_results=None, **options):
    """Require a refreshed ps; compare available instance data, then build StreamRequest."""
    from .stream_capture import StreamRequest
    now=time.monotonic_ns();s=deepcopy(selection)
    if s.get('contract_version')!=CONTRACT or s.get('selection_mode')!='user_selected_process':
        raise ValueError('user process selection required')
    snapshot=_snapshot(apps,s['host_package'],s['connect_key'],s['connection_generation'],now)
    if snapshot['snapshot_received_host_monotonic_ns']<=s['selected_snapshot_host_ns']:
        raise ValueError('refresh apps after user selection before starting')
    if not any(r['pid']==s['pid'] and r['name']==s['process_name'] for r in snapshot['related_processes']):
        raise ValueError('selected PID/name disappeared or changed; select again')
    current=available_instance(identity_results,s['pid'],now)
    for key in ('start_ticks','boot_id'):
        expected=s['instance'].get(key)
        if expected is not None and current.get(key)!=expected:
            raise ValueError('selected process instance changed or cannot be revalidated')
        if expected is not None:
            raw=identity_results['proc_stat' if key=='start_ticks' else 'boot_id']
            if raw.received_host_monotonic_ns<=s['selected_snapshot_host_ns']:
                raise ValueError('refresh known instance after user selection')
    s.update(preflight_instance=current,preflight_snapshot_sha256=snapshot['process_evidence_sha256'],
             preflight_snapshot_host_ns=snapshot['snapshot_received_host_monotonic_ns'])
    request=StreamRequest(session_id,s['connect_key'],s['host_package'],s['pid'],
        process_name=s['process_name'],connection_generation=s['connection_generation'],user_selection=s,**options)
    request.validate()
    return request


def validate_selection_receipt(request, apps, snapshot):
    s=request.user_selection
    if s is None:return
    if (s.get('contract_version'),s.get('selection_mode'),s.get('connect_key'),s.get('host_package'),
        s.get('pid'),s.get('process_name'),s.get('connection_generation'))!=(
        CONTRACT,'user_selected_process',request.connect_key,request.package,request.pid,
        request.expected_name,request.connection_generation):raise ValueError('selection differs from stream request')
    if (s.get('preflight_snapshot_sha256'),s.get('preflight_snapshot_host_ns'))!=(
        snapshot['process_evidence_sha256'],snapshot['snapshot_received_host_monotonic_ns']):
        raise ValueError('prepare selection with current fresh apps before capture')
