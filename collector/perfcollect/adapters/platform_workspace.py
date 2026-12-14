"""Common workspace lifecycle for event-producing backends."""
from datetime import datetime
from pathlib import Path
import signal
import threading
import time
import uuid

from perfcollect.capture.capture_output_scope import CaptureOutputScope
from perfcollect.capture.capture_outcome import CaptureOutcome
from platform_capture import BatchReceiver
from perfcollect.capture.platform_live import LiveBatchProjection, device_cpu_observation, harmony_cpu_device
from perfcollect.capture.platform_capture_policy import ApplicationCapturePolicy
from perfcollect.adapters.platform_targets import PlatformProcessTargets, PROCESS_SELECTION
from perfcollect.metrics.metric_registry import event_samples


def run_platform_capture(web, serial, backend, *, platform, policy: ApplicationCapturePolicy):
    warmup = getattr(backend, 'warmup', None)
    close_warmup = getattr(backend, 'close_warmup', None)
    try:
        if callable(warmup) and callable(close_warmup):
            warmup(serial)
        return _run_platform_capture(web, serial, backend, platform=platform, policy=policy)
    finally:
        if callable(close_warmup):
            close_warmup()


def _run_platform_capture(web, serial, backend, *, platform, policy: ApplicationCapturePolicy):
    execution = getattr(backend, 'execution', 'unknown')
    if execution not in ('device_capture', 'synthetic', 'offline_replay', 'unknown'):
        raise ValueError('Backend execution is unavailable or invalid')
    stop = threading.Event()
    live = LiveBatchProjection(platform=platform)
    def request_stop():
        stop.set()
        web.set_status(phase="saving", running=False, message="已请求停止，等待当前设备命令结束并保存…")
    def shutdown():
        request_stop()
        web.preparation.closed.set()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, lambda *_: shutdown())
    web.set_stop_callback(request_stop)
    web.set_shutdown_callback(shutdown)
    def applications(force=False):
        refresh=getattr(backend,'refresh_apps',None)
        return refresh(serial) if force and callable(refresh) else backend.apps(serial)
    process_selection = getattr(backend, 'supports_process_selection', False) is True
    if process_selection:
        configure = getattr(backend, 'set_process_evidence_root', None)
        if callable(configure):
            configure(Path(web.output_dir) / '_preparation' / platform)
        web.attach_device_services(context=serial, targets=PlatformProcessTargets(backend, serial, stop),
                                   applications=applications, abort=stop.set)
    else:
        web.platform_apps = applications
    web.set_pending_target("", "")
    def select_target(package, pattern=""):
        if web.status.get("phase") != "waiting" or stop.is_set():
            return False, "采集期间不能切换目标，请停止后重新选择。"
        if pattern and not (process_selection and pattern == PROCESS_SELECTION):
            return False, "此采集入口仅支持直接应用目标。"
        error = policy.target_error(package, '')
        if error:
            return False, error
        web.set_pending_target(package, pattern)
        return True, "已选择 " + package
    web.set_switch_callback(select_target)
    get_device_info = getattr(backend, 'device_info', None)
    default_window = getattr(backend, 'default_capture_window', None)
    default_window = default_window if isinstance(default_window, dict) else None
    capture_notice = getattr(backend, 'capture_notice', None)
    capture_notice = capture_notice if isinstance(capture_notice, str) else None
    profiles=getattr(backend,'capture_profiles',[])
    profiles=profiles if isinstance(profiles,list) else []
    device_info = get_device_info(serial) if callable(get_device_info) else None
    connection = device_info.get('connection') if isinstance(device_info, dict) else None
    if not isinstance(connection, dict) or not isinstance(connection.get('label'), str):
        connection = {"label": policy.connection_label}
    web.set_status(platform=platform, capture_format="perfcollect-platform-v1", phase="waiting", target="", process_pattern="",
                   supports_hosted_scene=getattr(backend, 'supports_hosted_scene', False) is True,
                   supports_selected_process_scene=process_selection,
                   supports_stream_probe=getattr(backend, 'supports_stream_probe', False) is True,
                   execution=execution,
                   device=serial, device_info=device_info, connection=connection, cores=None, pid=None,
                   platform_samples=0, platform_latest={}, platform_series=[], platform_batches=0,
                   platform_session_aggregates={},
                   start_validation_error=None, platform_backend_exited=False, platform_terminal_durable=False,
                   platform_output_closed=False,
                   platform_failure_reason=None,
                   platform_source_interval_ms=None, platform_arrival_interval_ms=None, platform_metric_interval_ms={}, platform_metric_numeric_counts={},
                   platform_source_intervals_ms={},platform_source_clocks={},
                   platform_persist_ms=None, platform_target=None,
                   platform_process_selection=None,
                   platform_probe_result=None, platform_capture_route=None,
                   platform_expected_sources=[],platform_source_states=None,platform_sidecar_states={},
                   platform_default_capture_window=default_window, platform_capture_window=None,
                   platform_capture_profiles=profiles,platform_capture_profiles_platform=platform,platform_capture_profile=getattr(backend,'capture_profile_id',getattr(backend,'event_capacity_profile',None)),
                   platform_capture_notice=capture_notice,
                   platform_terminal_status=None,
                   platform_last_batch_at=None, platform_started_at=None, message=policy.target_prompt)
    while not stop.wait(.1) and not web.preparation.closed.is_set():
        request = web.take_start_request()
        if stop.is_set() or web.preparation.closed.is_set():
            return CaptureOutcome("cancelled", "before_sampling", samples=0)
        if not request:
            continue
        try:
            scene, route, selected_process, collect_ordinary = _prepare_request(
                web, backend, serial, stop, policy, process_selection, request)
        except TimeoutError as exc:
            web.set_status(phase="waiting", start_validation_error=f"{exc}，可重新开始采集。")
            continue
        break
    else:
        return CaptureOutcome("cancelled", "before_sampling", samples=0)
    if callable(get_device_info):
        device_info = get_device_info(serial)
        web.set_status(device_info=device_info)
    if stop.is_set() or web.preparation.closed.is_set():
        return CaptureOutcome("cancelled", "before_sampling", samples=0)
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        with CaptureOutputScope(web.output_dir, platform, run_id) as output:
            paths = output.paths
            session_id = str(uuid.uuid4())
            configure_output = getattr(backend, 'configure_capture_output', None)
            if callable(configure_output):
                configure_output(paths.jsonl)
            capacity_profile = getattr(backend, 'event_capacity_profile', None)
            capacity_profile = capacity_profile if isinstance(capacity_profile, str) else None
            request_factory=getattr(backend,'capture_request_for_session',None)
            continuous_request=request_factory(session_id) if callable(request_factory) else None
            receiver = BatchReceiver(paths.jsonl, session_id, platform, execution=execution,
                                     device_info=device_info, capacity_profile=capacity_profile,
                                     continuous_request=continuous_request)
            export = None
            if platform == 'harmonyos':
                from perfcollect.reports.platform_export import RecordingExport
                export = RecordingExport(paths.jsonl)

            def close_receiver():
                receiver.close()
                if export is not None:
                    export.finish(receiver.ended)
                if receiver.ended:
                    from perfcollect.reports.platform_export import ensure_report_exports
                    ensure_report_exports(paths.jsonl)
                web.set_status(platform_output_closed=True)
            output.own(close_receiver)
            web.set_status(phase="running", running=True, platform_started_at=time.time(), report_name=paths.report_name,
                           run_id=run_id, hosted_scene=scene, platform_capture_route=route, started_at=datetime.now().strftime("%H:%M:%S"))
            def emit(event):
                # Windows/Python 3.12 monotonic uses ~15.6ms GetTickCount64;
                # QPC measures short validation/fsync work without rounding to zero.
                received_ns = time.perf_counter_ns()
                ack = receiver.emit(event)
                persisted_ns = time.perf_counter_ns()
                if export is not None and not ack["duplicate"]:
                    export.advance(receiver.stream.tell())
                if event['event'] == 'session_end' and not ack['duplicate']:
                    payload = event['payload']
                    failure = payload.get('failure') or {}
                    reason = str(failure.get('reason') or payload.get('reason') or '未知原因')[:2048]
                    web.set_status(platform_terminal_durable=True,
                                   platform_terminal_status=payload.get('status'),
                                   platform_failure_reason=reason if payload.get('status') == 'failed' else None)
                    if capacity_profile=='continuous_metrics_v1':
                        web.set_status(platform_source_states=((payload.get('source_summary') or {}).get('result') or {}).get('continuous',{}).get('sources'))
                    if isinstance(payload.get('probe_readiness'), dict):
                        web.set_status(platform_probe_result=payload['probe_readiness'])
                if event['event'] == 'session_info' and not ack['duplicate']:
                    payload = event['payload']
                    if capacity_profile=='continuous_metrics_v1':
                        web.set_status(platform_expected_sources=[name for name,policy in (payload.get('continuous_request') or {}).get('continuous',{}).get('sources',{}).items() if policy.get('enabled')])
                    if payload.get('public_capture_route') in ('ordinary_app_window','ios_stream','controlled_app_owned_n60','app_recording','ios_graphics','ios_combined','ios_network','ios_app_frames','ios_continuous'):
                        web.set_status(platform_capture_route=payload['public_capture_route'],
                                       platform_capture_window=payload.get('public_capture_window'),
                                       platform_capture_notice=(payload.get('public_notice')[:2048]
                                           if isinstance(payload.get('public_notice'),str) else capture_notice))
                if event['event']=='diagnostic' and event['payload'].get('kind')=='ios_network_state_v1' and not ack['duplicate']:
                    from perfcollect.adapters.ios.ios_network_state import device_state
                    info=dict(web.status.get('device_info') or {})
                    info['network_state']=device_state(event['payload']['observation'],info.get('network_state'))
                    web.set_status(device_info=info)
                if event['event']=='diagnostic' and event['payload'].get('kind')=='ios_sidecar_status_v1' and not ack['duplicate']:
                    payload=event['payload']
                    states=dict(web.status.get('platform_sidecar_states') or {})
                    states[payload['source']]={k:payload[k] for k in ('availability','reason','point_count')}
                    web.set_status(platform_sidecar_states=states)
                    if payload['source']=='network_state' and not (web.status.get('device_info') or {}).get('network_state'):
                        info=dict(web.status.get('device_info') or {})
                        info['network_state']={'state':'unknown','availability':'unavailable','reason':payload['reason']}
                        web.set_status(device_info=info)
                if event_samples(event) and not ack["duplicate"]:
                    latest = event["payload"]["samples"][-1]
                    if platform == "ios":
                        web.set_status(device_info=device_cpu_observation(web.status.get("device_info"), event["payload"]["samples"]))
                    elif platform == 'harmonyos':
                        device = web.status.get('device_info')
                        enriched = harmony_cpu_device(device, event['payload']['samples'])
                        if enriched is not device:
                            web.set_status(device_info=enriched)
                    web.set_status(platform_samples=receiver.count,
                                   **live.accept(event["payload"]["samples"], time.time(),
                                                 received_monotonic_ns=received_ns,
                                                 transport_received_ns=event["payload"].get("host_received_monotonic_ns"),
                                                 readonly_status=True,
                                                 persist_ms=(persisted_ns - received_ns) / 1000000))
                return ack
            try:
                if selected_process is not None:
                    result = backend.collect_selected_process(session_id, serial, request['name'],
                        selected_process, emit, stop, scene=scene, finite_probe=route == 'finite_stream_probe')
                    if isinstance(result, dict):
                        web.set_status(platform_probe_result=result)
                elif route == 'finite_stream_probe':
                    result = backend.collect_stream_probe(session_id, serial, request['name'], emit, stop, scene=scene)
                    if isinstance(result, dict):
                        web.set_status(platform_probe_result=result)
                elif scene is not None:
                    backend.collect_hosted_scene(session_id, serial, request["name"], scene, emit, stop)
                else:
                    (collect_ordinary or backend.collect)(session_id, serial, request["name"], emit, stop)
            finally:
                # Exiting the backend does not imply success or output closure.
                web.set_status(platform_backend_exited=True)
            if not receiver.ended or receiver.end_status not in ("complete", "cancelled"):
                reason = web.status.get('platform_failure_reason') or receiver.end_reason
                raise RuntimeError(reason or "采集未正常完成，原始证据已保留，请查看历史报告状态。")
    finally:
        web.set_status(running=False)

    return CaptureOutcome(receiver.end_status, receiver.end_reason or "backend_" + receiver.end_status, samples=receiver.count)


def _prepare_request(web, backend, serial, stop, policy, process_selection, request):
    error = policy.target_error(request.get("name"), "")
    if error:
        raise ValueError(error)
    scene = request.get('hosted_scene')
    route = request.get('capture_route')
    if route is not None and (route != 'finite_stream_probe' or getattr(backend, 'supports_stream_probe', False) is not True):
        raise ValueError('不支持的逐样本验证入口。')
    if (scene is not None and getattr(backend, 'supports_hosted_scene', False) is not True
            and not (process_selection and request.get('selected_process') is not None)):
        raise ValueError('此后端不支持宿主场景绑定。')
    selected_process = request.get('selected_process')
    if selected_process is not None and not process_selection:
        raise ValueError('此后端不支持用户选择进程。')
    profile = request.get('capture_profile')
    if profile is not None:
        current_profiles=getattr(backend,'capture_profiles',[])
        setter=getattr(backend,'set_capture_profile',None)
        if (not isinstance(current_profiles,list) or not callable(setter) or
                profile not in {p['id'] for p in current_profiles}):
            raise ValueError('当前后端不支持此采集方案。')
        setter(profile)
        options_setter=getattr(backend,'set_capture_options',None)
        options=request.get('capture_options',{})
        advertised=next(p for p in current_profiles if p['id']==profile)
        if (not isinstance(options,dict) or set(options)-{p['id'] for p in advertised.get('options',[])} or
                any(type(v) is not bool for v in options.values()) or (options and not callable(options_setter))):
            raise ValueError('当前后端不支持这些采集选项。')
        if callable(options_setter):
            options_setter(options)
        default_window=getattr(backend,'default_capture_window',None)
        capture_notice=getattr(backend,'capture_notice',None)
        web.set_status(platform_capture_profile=profile,platform_default_capture_window=default_window,
                       platform_capture_notice=capture_notice)
    elif request.get('capture_options') is not None:
        raise ValueError('采集选项必须绑定明确的采集方案。')
    elif callable(getattr(backend,'set_capture_options',None)):
        backend.set_capture_options({})
    # Resolve the selected capture route before creating any session files.
    prepare_ordinary = getattr(backend, 'prepare_ordinary_capture', None)
    if callable(prepare_ordinary) and route is None and selected_process is None and scene is None:
        collect_ordinary = prepare_ordinary(serial, stop)
    else:
        revalidate = getattr(backend, 'revalidate_connection', None)
        (revalidate if callable(revalidate) else backend.prepare)(serial)
        collect_ordinary = None
    validate_target = getattr(backend, 'validate_target', None)
    if callable(validate_target):
        validate_target(serial, request['name'], stop)
    return scene, route, selected_process, collect_ordinary
