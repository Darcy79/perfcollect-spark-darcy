"""Compare iOS Diagnostics cadences using identical owned four-source captures."""
import argparse
import asyncio
import json
import logging
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
MODES = {'baseline': (10, False), 'temp2': (2, False), 'network10': (10, True)}


async def capture(args):
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT.parents[1] / 'collector')]
    from perfcollect.adapters.ios.ios_continuous_backend import request_for
    from perfcollectios.continuous_native import ContinuousDecoder
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.frame_trace_source import bounded
    from perfcollectios.ios_target_preparation import capture_bundle_frames_owned
    from perfcollectios.network_state_sidecar import paired_usb
    from perfcollectios.rsd_route import validate_rsd, version_route

    policy = request_for(str(uuid.uuid4()), args.duration_s, raw_retention_bytes=4 << 20,
                         delivery_encoding='projection_ref_v1')
    budget = policy['continuous']
    with ContinuousDecoder(1, input_quota=budget['storage']['max_data_bytes'],
                           selected_quota=budget['limits']['max_selected_rows'], on_row=lambda row: None):
        pass
    interval, network = MODES[args.mode]
    sdk = PmdDvtSDK()
    sdk.budget.enable_stream()
    args.output.mkdir(exist_ok=False)
    config = {**policy, 'execute': True, 'allow_all_process': True, 'review': 'diagnostics-overhead-ab',
              'app_id': args.app_id, 'output': str(args.output / 'source'),
              'transport': {'kind': 'usb', 'serial': args.device_id}, 'temperature_enabled': True,
              'temperature_interval_s': interval, 'network_state_enabled': network}
    resources, unsettled = [], []
    result = {'mode': args.mode, 'duration_s': args.duration_s, 'status': 'failed', 'cleanup': [],
              'temperature_interval_s': interval, 'network_state_enabled': network}

    async def call(awaitable, stage, timeout=8):
        return await bounded(sdk.budget.guard(awaitable), timeout, stage=stage, unsettled=unsettled)

    try:
        client = await call(sdk.connect(serial=args.device_id, connection_type='USB',
                                       autopair=False, pair_timeout=0), 'usb')
        resources.append(('lockdown', client.close))
        if not paired_usb(client, args.device_id) or await call(client.get_developer_mode_status(), 'developer_mode') is not True:
            raise ValueError('Paired USB and Developer Mode required')
        provider = client
        if version_route(client.all_values, 'auto')['route'] == 'windows_usb_rsd_coredevice':
            owner = sdk.rsd_owner(client)
            resources.append(('rsd', owner.aclose))
            provider = await call(owner.aopen(), 'rsd')
            validate_rsd(provider, args.device_id, client.all_values)
        dvt = sdk.dvt(provider)
        resources.append(('dvt', dvt.close))
        await call(dvt.connect(), 'dvt')
        async with asyncio.timeout(args.duration_s + 100):
            captured = await capture_bundle_frames_owned(dvt, config, emit=lambda point: True,
                                                         sdk=sdk, diagnostics_lockdown=client)
        receipt = captured['continuous']
        result.update(status=receipt['status'], stop_reason=receipt['stop_reason'],
                      temperature_source=receipt.get('temperature_source'),
                      network_state_source=receipt.get('network_state_source'))
    except Exception as exc:
        result['error_type'] = type(exc).__name__
    finally:
        for name, close in reversed(resources):
            try:
                await bounded(close(), 2, stage=name + '_close', unsettled=unsettled)
                result['cleanup'].append({'resource': name, 'status': 'closed'})
            except Exception as exc:
                result['cleanup'].append({'resource': name, 'status': type(exc).__name__})
                result['status'] = 'failed'
        result['unsettled_stages'] = unsettled
    with (args.output / 'run.json').open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=True, allow_nan=False)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=MODES, default='baseline')
    parser.add_argument('--duration-s', type=int, default=90, choices=range(30, 121), metavar='30..120')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--device-id')
    parser.add_argument('--app-id')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not args.execute:
        print(json.dumps({'status': 'describe_only', 'device_commands': False, 'modes': MODES}))
        return 0
    if not (args.device_id and args.app_id and args.output):
        parser.error('execution requires --device-id, --app-id and fresh --output')
    logging.disable(logging.CRITICAL)
    result = asyncio.run(capture(args))
    print(json.dumps(result))
    return 0 if result['status'] == 'completed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
