"""Owned iOS FPS worker. Only invoked with a parent-authored request file."""
import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import threading


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())


async def execute(request, emit, stop):
    from perfcollectios import activity_frame_probe as probe
    from perfcollectios.native_activity_decoder import NativeDerivation
    from perfcollectios.activity_long_capture import StreamDecoder
    from perfcollectios.ios_target_preparation import prepare_targets_owned, capture_selected_frames_owned
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.frame_trace_source import bounded
    from perfcollectios.rsd_route import version_route, validate_rsd
    # Fail locally before opening a phone if either native profile is invalid.
    probe.verify_sdk_contract()
    preflight = NativeDerivation({'pid': 1}, probe.Limits())
    preflight.close()
    with StreamDecoder(1, lambda row: None):
        pass
    continuous=request.get('continuous_request')
    if continuous is not None:
        from ios_continuous_contract import validate_request
        from ios_continuous_backend import verify_sources
        from perfcollectios.continuous_native import ContinuousDecoder
        continuous=validate_request(continuous);verify_sources(Path(request['ios_source']))
        limits=continuous['continuous']['limits']
        with ContinuousDecoder(1,input_quota=continuous['continuous']['storage']['max_data_bytes'],
                               selected_quota=limits['max_selected_rows'],on_row=lambda row:None):
            pass
    sdk = PmdDvtSDK()
    sdk.budget.enable_stream()
    resources, unsettled = [], []
    audit=None
    async_stop=asyncio.Event()
    async def forward_stop():
        while not stop.is_set():await asyncio.sleep(.05)
        async_stop.set()
    stop_forwarder=asyncio.create_task(forward_stop())
    result = {'status': 'failed', 'cleanup': [], 'mode': request['mode']}
    async def call(coro, stage, timeout=8):
        return await bounded(sdk.budget.guard(coro), timeout, stage=stage, unsettled=unsettled)
    try:
        client = await call(sdk.connect(serial=request['serial'], connection_type='USB',
                                       autopair=False, pair_timeout=0), 'usb_connect')
        resources.append(('lockdown', client.close))
        if client.udid != request['serial'] or client.paired is not True:
            raise ValueError('Trusted USB identity required')
        if getattr(getattr(client.service, 'mux_device', None), 'connection_type', None) != 'USB':
            raise ValueError('Selected transport is not USB')
        if await call(client.get_developer_mode_status(), 'developer_mode') is not True:
            raise ValueError('Developer mode is not enabled')
        provider = client
        if version_route(client.all_values, 'auto')['route'] == 'windows_usb_rsd_coredevice':
            owner = sdk.rsd_owner(client)
            resources.append(('rsd', owner.aclose))
            provider = await call(owner.aopen(), 'rsd_open')
            validate_rsd(provider, request['serial'], client.all_values)
        dvt = sdk.dvt(provider)
        resources.append(('dvt', dvt.close))
        await call(dvt.connect(), 'dvt_open')
        if request['mode'] == 'prepare':
            payload = await prepare_targets_owned(dvt, sdk, request['output'],
                                                 app_id=request['app_id'], stop_event=async_stop)
        else:
            diagnostic=request.get('receive_audit') is True
            if diagnostic:
                from perfcollectios.receive_audit import ReceiveAudit
                audit=ReceiveAudit(Path(request['output']).parent/'receive-audit')
                audit.attach(dvt)
            payload = await capture_selected_frames_owned(dvt,
                {'execute': True, 'allow_all_process': True, 'app_id': request['app_id'],
                 'pid': request['selection']['pid'], 'output': request['output'],
                 'profile': 'long_180s', 'review': 'public-owned-ios-fps-180s',
                 'transport': {'kind': 'usb', 'serial': request['serial']},
                 **(continuous or {})},
                request['selection'], emit=emit, preparation_owner_closed=True,
                sdk=sdk, stop_event=async_stop,
                **({'receive_audit':audit,'diagnostic_duration_s':25} if diagnostic else {}))
        result['result'] = payload
        result['status'] = 'returned'
    except BaseException as exc:
        result['error'] = {'type': type(exc).__name__, 'reason': str(exc)[:1024]}
    finally:
        for name, close in reversed(resources):
            try:
                await bounded(close(), 2, stage=name+'_close', unsettled=unsettled)
                result['cleanup'].append({'action': name, 'status': 'closed'})
            except BaseException as exc:
                result['cleanup'].append({'action': name, 'status': 'failed', 'reason': str(exc)[:512]})
        if audit is not None:
            try:
                result['receive_audit']=audit.close(owner_closed=not unsettled and all(item['status']=='closed' for item in result['cleanup']))
            except BaseException as exc:
                result['receive_audit']={'status':'failed','error':type(exc).__name__+': '+str(exc)[:512]}
        result['wire_budget'] = sdk.budget.snapshot()
        result['unsettled'] = unsettled
        if continuous is not None and isinstance(result.get('result',{}).get('continuous'),dict):
            result['result']['continuous']['outer_owner_audit']={
                'status':'closed' if not unsettled and all(row['status']=='closed' for row in result['cleanup']) else 'failed',
                'cleanup':result['cleanup'],'unsettled':unsettled}
        stop_forwarder.cancel()
        await asyncio.gather(stop_forwarder,return_exceptions=True)
    return result


def main():
    request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    sys.path.insert(0, str(Path(request['ios_source']) / 'src'))
    from ios_app_frames import verify_sources
    verify_sources(Path(request['ios_source']))
    stopped, acknowledgements = threading.Event(), queue.Queue(maxsize=1)
    def controls():
        for line in sys.stdin:
            if len(line) > 128:
                stopped.set(); return
            try:
                message = json.loads(line)
                if message.get('stop'):
                    stopped.set()
                else:
                    acknowledgements.put_nowait(message)
            except (ValueError, queue.Full):
                stopped.set(); return
        stopped.set()
    threading.Thread(target=controls, daemon=True).start()
    sequence = 0
    def emit(point):
        nonlocal sequence
        line = json.dumps({'point': point, 'seq': sequence}, ensure_ascii=False, allow_nan=False)
        if len(line.encode('utf-8')) > (1024**2 if request.get('continuous_request') is not None else 128*1024):
            raise ValueError('IPC point exceeds bound')
        print(line, flush=True)
        ack = acknowledgements.get(timeout=5)
        if ack != {'ack': sequence}:
            raise ValueError('Public durable ACK mismatch')
        sequence += 1
        return True
    result = asyncio.run(execute(request, emit, stopped))
    write(request['result_file'], result)
    print(json.dumps({'finished': True}), flush=True)


if __name__ == '__main__':
    main()
