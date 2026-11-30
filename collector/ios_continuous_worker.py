"""Owned continuous iOS bundle worker and durable IPC acknowledgements."""
import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time

WARMUP_TTL_S = 120
WARMUP_HANDOFF_S = 3
CONTROL_LIMIT = 64 * 1024


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())


def validate_capture_request(request):
    from ios_backend import validate_worker_policy
    if (not isinstance(request,dict) or request.get('mode')!='capture' or request.get('target_mode')!='bundle_main' or
            {'selection','selected_process','pid','hosted_scene','receive_audit'} & request.keys()):
        raise ValueError('Public iOS worker requires direct bundle capture')
    return validate_worker_policy(request.get('continuous_request'))


async def execute(request, emit, stop, on_selected, on_ready=None, *, await_start=None):
    warmup = await_start is not None
    continuous = None if warmup else validate_capture_request(request)
    if not callable(on_ready) and (warmup or continuous['continuous'].get('stop_policy') == 'manual'):
        raise ValueError('Public iOS manual capture requires readiness acknowledgement')
    if not callable(on_selected):
        raise ValueError('Public iOS capture requires a durable target acknowledgement')
    from ios_backend import verify_sources
    verify_sources(Path(request['ios_source']))
    from perfcollectios import activity_frame_probe as probe
    from perfcollectios.dvt_api import PmdDvtSDK, open_continuous_dvt
    from perfcollectios.frame_trace_source import bounded
    try:
        probe.verify_sdk_contract()
        sdk = PmdDvtSDK()
        sdk.budget.enable_stream()
    except Exception as exc:
        return {'status': 'failed', 'cleanup': [], 'mode': request['mode'],
                'error': {'type': type(exc).__name__, 'stage': 'sdk_setup', 'reason': str(exc)[:1024]}}
    resources, unsettled = [], []
    async_stop=asyncio.Event()
    async def forward_stop():
        while not stop.is_set():await asyncio.sleep(.05)
        async_stop.set()
    stop_forwarder=asyncio.create_task(forward_stop())
    result = {'status': 'failed', 'cleanup': [], 'mode': request['mode']}
    stage = 'usb_connect'
    async def call(coro, stage, timeout=8):
        options = {'stop_event': async_stop} if warmup else {}
        if stage == 'remote_pairing_rsd_open':
            # Opening this route includes pair verification, TLS and the RSD handshake.
            # Match the wireless preparation deadline and honor Stop during setup.
            timeout = 20
            options['stop_event'] = async_stop
        return await bounded(sdk.budget.guard(coro), timeout, stage=stage, unsettled=unsettled, **options)
    try:
        def set_stage(value):
            nonlocal stage
            stage = value
        dvt, client, _ = await open_continuous_dvt(
            sdk, serial=request['serial'], connection_type=request.get('connection_type', 'USB'),
            call=call, resources=resources, set_stage=set_stage,
            remote_pairing_endpoint=request.get('remote_pairing_endpoint'))
        if warmup:
            stage = 'warmup_lease'
            request, reason = await await_start(client, dvt, sdk, async_stop)
            if request is None:
                result.update(status='closed', reason=reason)
            else:
                continuous = validate_capture_request(request)
                budget = sdk.budget
                names = ('wire_bytes', 'fragments', 'progress_wire_bytes', 'progress_fragments')
                result['warmup'] = {'reused': True, 'worker_pid': os.getpid(),
                                    'setup_counters': {name: getattr(budget, name) for name in names}}
                for name in names:
                    setattr(budget, name, 0)
                result['mode'] = 'capture'
        if request is not None:
            stage = 'capture'
            await _capture(request, continuous, dvt, client, sdk, async_stop, emit, on_selected, on_ready, result)
    except BaseException as exc:
        result['error'] = {'type': type(exc).__name__, 'stage': stage, 'reason': str(exc)[:1024]}
    finally:
        for name, close in reversed(resources):
            try:
                await bounded(close(), 2, stage=name+'_close', unsettled=unsettled)
                result['cleanup'].append({'action': name, 'status': 'closed'})
            except BaseException as exc:
                result['cleanup'].append({'action': name, 'status': 'failed', 'reason': str(exc)[:512]})
        result['wire_budget'] = sdk.budget.snapshot()
        result['unsettled'] = unsettled
        if isinstance(result.get('result',{}).get('continuous'),dict):
            result['result']['continuous']['outer_owner_audit']={
                'status':'closed' if not unsettled and all(row['status']=='closed' for row in result['cleanup']) else 'failed',
                'cleanup':result['cleanup'],'unsettled':unsettled}
        stop_forwarder.cancel()
        await asyncio.gather(stop_forwarder,return_exceptions=True)
    return result


async def _capture(request, continuous, dvt, client, sdk, async_stop, emit, on_selected, on_ready, result):
    from perfcollectios.ios_target_preparation import capture_bundle_frames_owned
    cfg={'execute':True,'allow_all_process':True,'app_id':request['app_id'],'output':request['output'],
         'review':'public-owned-ios-continuous','transport':{'kind':('remote_pairing' if request.get('connection_type') == 'RemotePairing' else request.get('connection_type','USB').lower()),'serial':request['serial']},
         'coreprofile_graphics_enabled':True,**continuous}
    if request.get('temperature_enabled') is True:
        cfg['temperature_enabled']=True
        cfg['temperature_interval_s']=request.get('temperature_interval_s',10)
        if cfg['transport']['kind'] == 'remote_pairing':
            cfg['transport']['endpoint'] = dict(request['remote_pairing_endpoint'])
    if request.get('network_state_enabled') is True:
        cfg['network_state_enabled']=True
    observe_wechat = (request['app_id'] == 'com.tencent.xin' and cfg['transport']['kind'] == 'usb'
                      and continuous['continuous']['sources']['network']['enabled'])
    if observe_wechat:
        cfg['wechat_network_attribution_enabled'] = True
    result['result']=await capture_bundle_frames_owned(dvt,cfg,emit=emit,sdk=sdk,stop_event=async_stop,
        on_selected=on_selected,on_ready=on_ready,
        diagnostics_lockdown=client if observe_wechat or cfg.get('network_state_enabled') else None)
    result['status'] = 'returned'


def _lease_identity(client, dvt, sdk, serial, connection_type='USB'):
    connection = dvt.dtx
    reader = connection._reader_task
    if sdk.budget.failed.is_set() or connection._closed or reader is None or reader.done():
        return None
    if connection_type == 'USB':
        service = client.service
        writer = service.writer
        if (client.udid != serial or client.paired is not True or
                getattr(service.mux_device, 'connection_type', None) != 'USB' or
                writer is None or writer.is_closing()):
            return None
    elif connection_type != 'RemotePairing' or client is not None:
        return None
    # Remote DVT is opened only after open_remote_pairing_rsd verifies this UDID.
    return {'serial': serial, 'connection_type': connection_type, 'paired': True, 'worker_pid': os.getpid()}


def _read_capture_request(path):
    with Path(path).open('rb') as stream:
        data = stream.read(CONTROL_LIMIT + 1)
    if len(data) > CONTROL_LIMIT:
        raise ValueError('iOS capture request exceeds IPC budget')
    request = json.loads(data)
    validate_capture_request(request)
    return request


async def _await_lease(bootstrap, controls, configure, client, dvt, sdk, stop, *, ttl_s=WARMUP_TTL_S):
    serial = bootstrap['serial']
    route = bootstrap.get('connection_type', 'USB')
    identity = _lease_identity(client, dvt, sdk, serial, route)
    if identity is None:
        return None, 'dvt_unhealthy'
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ttl_s
    print(json.dumps({'warmup_ready': identity}), flush=True)
    request = None
    while not stop.is_set() and loop.time() < deadline:
        identity = _lease_identity(client, dvt, sdk, serial, route)
        if identity is None:
            return None, 'dvt_unhealthy'
        try:
            message = controls.get_nowait()
        except queue.Empty:
            await asyncio.sleep(.05)
            continue
        if message == {'probe': True} and request is None:
            print(json.dumps({'warmup_health': identity}), flush=True)
        elif set(message) == {'start'} and request is None and isinstance(message['start'], str):
            request = _read_capture_request(message['start'])
            if (request.get('connection_type','USB') != route or request['serial'] != serial
                    or request.get('remote_pairing_endpoint') != bootstrap.get('remote_pairing_endpoint')
                    or Path(request['ios_source']).resolve() != Path(bootstrap['ios_source']).resolve()):
                raise ValueError('Warmup start differs from the owned route or source root')
            deadline = loop.time() + WARMUP_HANDOFF_S
            print(json.dumps({'warmup_claimed': identity}), flush=True)
        elif message == {'start_ack': True} and request is not None:
            configure(request)
            return request, None
        else:
            raise ValueError('Invalid iOS warmup control')
    if stop.is_set():
        return None, 'closed'
    return None, 'handoff_timeout' if request is not None else 'expired'


def main():
    warmup = len(sys.argv) in (4, 6) and sys.argv[1] == '--warmup'
    if warmup:
        serial = sys.argv[3]
        if not serial or len(serial) > 1024 or any(c.isspace() for c in serial):
            raise ValueError('Explicit iOS device ID required')
        bootstrap = {'mode': 'warmup', 'ios_source': sys.argv[2], 'serial': serial}
        if len(sys.argv) == 6:
            bootstrap.update(connection_type='RemotePairing',
                             remote_pairing_endpoint={'host':sys.argv[4], 'port':int(sys.argv[5])})
    else:
        bootstrap = _read_capture_request(sys.argv[1])
    sys.path.insert(0, str(Path(bootstrap['ios_source']) / 'src'))
    from ios_backend import verify_sources
    verify_sources(Path(bootstrap['ios_source']))
    stopped, acknowledgements = threading.Event(), queue.Queue(maxsize=1)
    def controls():
        limit = CONTROL_LIMIT if warmup else 128
        while line := sys.stdin.readline(limit + 1):
            if len(line.encode('utf-8')) > limit:
                break
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError('Expected an IPC control object')
                if message == {'stop': True}:
                    stopped.set()
                else:
                    acknowledgements.put_nowait(message)
            except (ValueError, queue.Full):
                break
        # On parent death, give the owned SDK its bounded normal close first.
        # A stalled event loop must not leave this idle owner behind indefinitely.
        stopped.set()
        if warmup and not exiting.wait(40):
            os._exit(2)
    exiting = threading.Event()
    threading.Thread(target=controls, daemon=True).start()
    sequence = 0
    ipc_lock = threading.Lock()
    request = None
    temperature_reader = temperature_cursor = network_reader = network_cursor = None
    def configure(capture_request):
        nonlocal request, temperature_reader, temperature_cursor, network_reader, network_cursor
        request = capture_request
        if request.get('temperature_enabled') is True:
            from perfcollectios import temperature_sidecar as temperature_reader
            temperature_cursor = temperature_reader.Cursor()
        if request.get('network_state_enabled') is True:
            from perfcollectios import network_state_sidecar as network_reader
            network_cursor = network_reader.Cursor()
    if not warmup:
        configure(bootstrap)
    def temperatures():
        nonlocal temperature_cursor
        if temperature_reader is None:return
        cursor,points=temperature_reader.read_committed_points(Path(request['output'])/'temperature',temperature_cursor)
        for point in points:
            seq=point['point_seq']
            line=json.dumps({'temperature':point,'seq':seq},ensure_ascii=False,allow_nan=False)
            if len(line.encode('utf8'))>128*1024:raise ValueError('Temperature IPC byte bound')
            print(line,flush=True)
            if acknowledgements.get(timeout=5)!={'temperature_ack':seq}:raise ValueError('Temperature ACK mismatch')
        temperature_cursor=cursor
    def networks():
        nonlocal network_cursor
        if network_reader is None:return
        cursor,points=network_reader.read_committed_points(Path(request['output'])/'network-state',network_cursor)
        for point in points:
            seq=point['point_seq']
            line=json.dumps({'network_state':point,'seq':seq},ensure_ascii=False,allow_nan=False)
            if len(line.encode('utf8'))>4096:raise ValueError('Network IPC byte bound')
            print(line,flush=True)
            if acknowledgements.get(timeout=5)!={'network_state_ack':seq}:raise ValueError('Network ACK mismatch')
        network_cursor=cursor
    def emit(point):
        # Delivery runs in its own executor while sources may still be starting.
        with ipc_lock:
            return emit_locked(point)
    next_sidecar_check = 0.0
    def emit_locked(point):
        nonlocal sequence, next_sidecar_check
        line = json.dumps({'point': point, 'seq': sequence}, ensure_ascii=False, allow_nan=False)
        if len(line.encode('utf-8')) > 1024**2:
            raise ValueError('IPC point exceeds bound')
        print(line, flush=True)
        ack = acknowledgements.get(timeout=5)
        if ack != {'ack': sequence}:
            raise ValueError('Public durable ACK mismatch')
        sequence += 1
        # Sidecars have their own timestamps and terminal drain. Check their
        # committed prefixes after the primary point is durable, at most 2 Hz.
        if time.monotonic() >= next_sidecar_check:
            temperatures()
            networks()
            next_sidecar_check = time.monotonic() + 0.5
        return True
    def accept_target(target):
        print(json.dumps({'owned_target':target},ensure_ascii=False,allow_nan=False),flush=True)
        return acknowledgements.get(timeout=5)=={'target_ack':True}
    def accept_ready(event):
        with ipc_lock:
            print(json.dumps({'ready': event}, ensure_ascii=False, allow_nan=False), flush=True)
            return acknowledgements.get(timeout=5) == {'ready_ack': True}
    async def await_start(client, dvt, sdk, stop):
        return await _await_lease(bootstrap, acknowledgements, configure, client, dvt, sdk, stop)
    result = asyncio.run(execute(bootstrap, emit, stopped, accept_target, accept_ready,
                                 await_start=await_start if warmup else None))
    if request is None:
        terminal = {key: result[key] for key in ('status', 'reason', 'error', 'cleanup', 'unsettled') if key in result}
        print(json.dumps({'warmup_closed': terminal}, ensure_ascii=False), flush=True)
        exiting.set()
        return
    temperatures()
    networks()
    if network_reader is not None:
        directory=Path(request['output'])/'network-state'
        if directory.exists():
            sealed=network_reader.verify_seal(directory)
            if sealed is None or network_cursor!=sealed[1]:raise ValueError('Network terminal prefix not fully delivered')
    if temperature_reader is not None:
        directory=Path(request['output'])/'temperature'
        if directory.exists():
            sealed=temperature_reader.verify_seal(directory)
            if sealed is None or temperature_cursor!=sealed[1]:raise ValueError('Temperature terminal prefix not fully delivered')
    write(request['result_file'], result)
    print(json.dumps({'finished': True}), flush=True)
    exiting.set()


if __name__ == '__main__':
    main()
