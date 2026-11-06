"""Finite ordinary-app CPU/PSS validation; not a production readiness claim."""
from .hosted_target import select_host_binding,host_process_snapshot
from .stream_capture import StreamRequest,collect_stream


def _validate_window(request):
    request.validate()
    if request.expected_name!=request.package:
        raise ValueError('ordinary App window requires the exact main process name')
    if request.rounds>30 or isinstance(request.timeout_s,bool) or request.timeout_s>60:
        raise ValueError('App validation window is at most 30 rounds and 60 seconds')


def prepare_app_window(apps_response, session_id, connect_key, package, *,
        connection_generation, selected_pid=None, rounds=30, timeout_s=45, idle_timeout_s=5,
        include_temperature=False,include_fps=False,include_network=False,include_gpu=False):
    """Pure preparation using a fresh exact main-process snapshot, no queries."""
    binding=select_host_binding(apps_response,session_id,connect_key,package,selected_pid=selected_pid)
    request=StreamRequest(session_id,connect_key,package,binding.selected_pid,rounds=rounds,
        process_name=package,timeout_s=timeout_s,idle_timeout_s=idle_timeout_s,
        connection_generation=connection_generation,include_temperature=include_temperature,
        include_fps=include_fps,include_network=include_network,include_gpu=include_gpu)
    _validate_window(request)
    return request


def collect_app_window(adapter, request, emit, stop_event=None, *, apps_response,help_response,
        authorized=False,allow_unverified_remote_stop=False,runner=None):
    """Run one explicitly authorized finite window with strict per-round validation.

    This bypasses only the prior incremental-delivery qualification for this
    validation window. It does not promote readiness or prove remote cleanup.
    """
    _validate_window(request)
    if authorized is not True or allow_unverified_remote_stop is not True:
        raise ValueError('explicit App window authorization and unverified remote-stop acceptance required')
    snapshot=host_process_snapshot(apps_response,request.package)
    if snapshot['status']!='observed' or request.pid not in snapshot['host_pids']:
        raise ValueError('selected exact App main PID no longer observed; select again')
    return collect_stream(adapter,request,emit,stop_event,apps_response=apps_response,
        help_response=help_response,runner=runner,_finite_app_validation=True)
