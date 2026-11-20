"""Public draft event bridge for one controlled App N60 owned session."""
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
import json
import threading

from . import __version__
from .adapter import ADAPTER_CONTRACT,ADAPTER_ID,_metric,_target
from .core import CaptureResult
from .frame_jank import JANK_KEYS, frame_interval_fields
from .hosted_target import select_host_binding
from .owned_probe import execute_owned_probe
from .raw_spool import owned_spool_archive
from .sampling_rates import metric_timing
from .stream_capture import StreamRequest,stream_readiness

MODE='controlled_app_owned_n60'
OPTIONAL_METRICS = {
    'include_temperature': ('temperature', ('therm_',), ()),
    'include_fps': ('FPS/frame intervals/refresh rate/Jank', (), ('fps', 'frame_intervals_ns', 'refreshrate') + JANK_KEYS),
    'include_network': ('network', (), ('net_up_delta', 'net_down_delta')),
    'include_gpu': ('GPU load/frequency', (), ('gpu_load', 'gpu_cur_freq')),
}


def select_app_metrics(request, metrics):
    prefixes = ('cpu_', 'mem_', 'sys_mem_')
    keys = set()
    for option, (_, extra_prefixes, extra_keys) in OPTIONAL_METRICS.items():
        if getattr(request, option):
            prefixes += extra_prefixes
            keys.update(extra_keys)
    return {key: _metric(metric, key) for key, metric in metrics.items()
            if key.startswith(prefixes) or key in keys}


def prepare_app_owned(adapter,apps_response,session_id,connect_key,package,*,help_response,
                      connection_generation,selected_pid=None,timeout_s=90,idle_timeout_s=5,
                      include_temperature=False,include_fps=False,include_network=False,include_gpu=False):
    """Pure snapshot preparation, no process/device launch or capability promotion."""
    binding=select_host_binding(apps_response,session_id,connect_key,package,selected_pid=selected_pid)
    request=StreamRequest(session_id,connect_key,package,binding.selected_pid,rounds=60,
        process_name=package,timeout_s=timeout_s,idle_timeout_s=idle_timeout_s,connection_generation=connection_generation,
        include_temperature=include_temperature,include_fps=include_fps,
        include_network=include_network,include_gpu=include_gpu)
    readiness=stream_readiness(request,apps_response,help_response)
    enabled = [label for option, (label, _, _) in OPTIONAL_METRICS.items() if getattr(request, option)]
    metrics = 'CPU/PSS and CPU/memory fields visible in the same -c -r stream'
    unverified = ['retail_shell_proc_identity', 'owned_signal_wait_and_eof', 'single_device_stream_beyond_30',
                  'metric_accuracy_and_memory_kB_base']
    if enabled:
        metrics += '; requested in the same stream: ' + ', '.join(enabled)
        unverified.append('owned_optional_metric_combination: ' + readiness['command_family'])
    return {'format':'harmony-app-owned-preparation-v1','capture_mode':MODE,'status':'prepared_for_controlled_probe',
        'request':asdict(request),'target':{'package':package,'pid':request.pid,'process_name':request.expected_name,
            'connect_key':connect_key,'process_snapshot_sha256':binding.process_evidence_sha256},
        'backend_executable':str(adapter.client.executable),'readiness':readiness,
        'limits':{'rounds':60,'timeout_s':timeout_s,'idle_timeout_s':idle_timeout_s,'max_raw_bytes':8*1024*1024,
            'max_prefix_bytes':65536,'owned_stop_grace_s':10,'main_transports':1,'automatic_restart':False},
        'metrics':metrics,
        'device_qualification':'probe_required','ordinary_recording':False,
        'unverified':unverified,
        'raw_storage':'caller-owned exclusive spool directory; disk before sample ACK'}


def collect_app_owned(adapter,preparation,emit,stop_event=None,*,spool_directory,apps_response,help_response,
                      authorized=False,allow_unverified_remote_stop=False,transport=None):
    """One driver, draft-compatible events, durable sink ACK before point count.

    No implicit discover/retry/capture; supplied apps/help must still be fresh.
    transport injection is for offline tests only and remains marked as such.
    """
    if authorized is not True or allow_unverified_remote_stop is not True:
        raise ValueError('explicit controlled N60 authorization and unverified stop acceptance required')
    request=StreamRequest(**preparation['request'])
    current=prepare_app_owned(adapter,apps_response,request.session_id,request.connect_key,request.package,
        help_response=help_response,connection_generation=request.connection_generation,selected_pid=request.pid,
        timeout_s=request.timeout_s,idle_timeout_s=request.idle_timeout_s,
        **{option: getattr(request, option) for option in OPTIONAL_METRICS})
    if preparation!=current:raise ValueError('controlled preparation differs from current exact identity/parameters; prepare again')
    path=Path(spool_directory).absolute()
    if path.exists():raise FileExistsError('exclusive new owned spool directory required')
    stop=stop_event if stop_event is not None else threading.Event()
    seq=count=0;seen={};terminal_result=None
    def send(kind,payload):
        nonlocal seq
        event={'contract_version':ADAPTER_CONTRACT,'platform':'harmonyos','adapter_id':ADAPTER_ID,
            'adapter_version':__version__,'session_id':request.session_id,'event_seq':seq,
            'event':kind,'payload':deepcopy(payload)}
        if emit(event) is False:raise RuntimeError('controlled App sink rejected event')
        seq+=1
    def forward(event):
        nonlocal count,terminal_result
        kind=event['event'];payload=event['payload']
        if kind=='probe_start':
            send('session_info',{'capture_request':asdict(request),'capture_mode':MODE,'capture_route':MODE,
                'preparation':current,'probe_protocol':payload,'ordinary_recording':False,
                'remote_cleanup':'unverified','notice':'受控有限采集：最多60点；真机owned停止资格仍未验证。'})
        elif kind=='raw_segment':
            send('diagnostic',{'stage':'owned_raw_segment',**payload,'spool_directory':path.name,
                'raw_file':path.name+'/raw.bin','index_file':path.name+'/segments.jsonl',
                'durability':'raw+index fsync completed before this event; prefix is not full output'})
        elif kind=='sample_batch':
            native=payload['samples'][0]['native'];stamp=native['ts']
            if payload['samples'][0]['seq']!=count:raise ValueError('owned probe ACK sequence mismatch')
            metrics=select_app_metrics(request,native['metrics'])
            batch=f'{request.session_id}:owned-round:{count}'
            reference={'format':'harmony-owned-spool-ref-v1','directory':path.name,
                'raw_file':path.name+'/raw.bin','index_file':path.name+'/segments.jsonl',
                'through_segment':payload['raw_segment_through'],'control_protocol':'PCH1',
                'scope':'indexed raw stream prefix through this acknowledged boundary; not full capture'}
            sample={'sample_id':batch+':sample:0','seq':count,'index':0,'target':_target(request,native),
                'source_timestamp':{'value':stamp,'unit':'ms','clock_domain':'SP_daemon_timestamp_epoch_unverified'},
                'metrics':metrics,'metric_timing':metric_timing(metrics,stamp,seen),'native':native,
                'hosted_target':{'mini_program_attribution':'unknown','collection_scope':'exact App main process'}}
            if request.include_fps and transport is None:
                sample.update(frame_interval_fields(metrics))
            send('sample_batch',{'batch_id':batch,'validation':'passed','samples':[sample],
                'capture_mode':MODE,'stream_mode':'independent_validated_rounds',
                'host_received_monotonic_ns':payload['received_host_monotonic_ns'],
                'round_observation':{'local_process_running_at_read':payload['local_process_running_at_read'],
                    'raw_segment_id':payload['raw_segment_through']['segment_id']},
                'raw_evidence':{'text':json.dumps({'owned_spool_ref':reference},ensure_ascii=False),
                    'owned_spool_ref':reference,'complete':False,'reason':'live prefix reference; finalized archive follows in terminal'}})
            count+=1
        elif kind=='probe_end':
            if payload['sample_count']!=count:raise ValueError('probe terminal differs from public ACK count')
            archive=None;archive_failure=None
            if payload.get('local_transport_started') is not False:
                try:archive=owned_spool_archive(path,request.session_id)
                except (OSError,ValueError,KeyError) as exc:archive_failure=str(exc)
            status={'stopped':'cancelled','complete':'complete','incomplete':'failed'}[payload['status']]
            if archive_failure:status='failed'
            reason=payload['failure'] or archive_failure or (
                'stop requested before launch' if payload.get('local_transport_started') is False else
                'user_stop_owned_drained' if status=='cancelled' else
                'finite_owned_source_ended' if status=='complete' else 'owned transport/control incomplete')
            terminal_result=CaptureResult(status,reason,count,count)
            evidence=deepcopy(payload)
            if evidence.get('transport'):
                evidence['transport'].pop('stdout_prefix',None);evidence['transport'].pop('stderr_prefix',None)
            send('session_end',{**asdict(terminal_result),'capture_mode':MODE,'capture_route':MODE,
                'termination_kind':{'failed':'source_failure','cancelled':'user_stop','complete':'source_ended'}[status],
                **({'local_transport_started':False} if payload.get('local_transport_started') is False else {}),
                'remote_cleanup':payload['remote_cleanup'],'owned_probe':evidence,'spool_archive':archive,
                'archive_failure':archive_failure,'device_qualification':'probe_required','ordinary_recording':False})
    # Existing stop-before-launch behavior is a complete, zero-point public
    # session, with no spool creation and no transport/owner action.
    if stop.is_set():
        forward({'event':'probe_start','payload':{'not_launched':True}})
        result=CaptureResult('cancelled','stop requested before launch',0,0)
        send('session_end',{**asdict(result),'capture_mode':MODE,'termination_kind':'user_stop',
            'capture_route':MODE,'remote_cleanup':'unverified','local_transport_started':False,
            'device_qualification':'probe_required','ordinary_recording':False,'spool_archive':None})
        return result
    execute_owned_probe(adapter.client,request,path,forward,apps_response=apps_response,help_response=help_response,
        authorized=True,stop_event=stop,transport=transport)
    if terminal_result is None:raise RuntimeError('owned capture returned without acknowledged terminal')
    return terminal_result
