"""Observe a bounded pcapd sample and retain only interface evidence."""
import argparse
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectios.pcapd_sample import HEADER_BYTES, collect, empty_sample as _empty_sample, packet_fields, preflight

FORMAT = 'perfcollectios-pcapd-interface-probe-v1'
WINDOW_S = 2
MAX_PACKETS = 128
MAX_FRAMED_BYTES = 1 << 20
MAX_FRAME_BYTES = 128 << 10
PARENT_TIMEOUT_S = 25
MAX_REPORT_BYTES = 64 << 10


def empty_sample(target_pid):
    return _empty_sample(target_pid, window_s=WINDOW_S, packet_limit=MAX_PACKETS,
                         frame_byte_limit=MAX_FRAME_BYTES, framed_byte_limit=MAX_FRAMED_BYTES)


def wifi_projection(result):
    active = ('wifi_link_active', 'wifi_associated')
    before, after = (result.get(side, {}).get('value') for side in ('before', 'after'))
    return 'associated_at_both_observations' if before in active and after in active else 'unknown'

async def capture(args):
    from perfcollectios.device_network import prepare_network
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.frame_trace_source import bounded
    from perfcollectios.rsd_route import validate_rsd, version_route

    sample = empty_sample(args.target_pid)
    report = {'format': FORMAT, 'status': 'failed', 'route_requested': args.route, 'cleanup': [],
              'sample': sample, 'wifi_snapshots': {}, 'filter_location': 'host_after_usb_receive',
              'transport_carries_payload': True, 'payload_retained': False}
    owners, unsettled = [], []
    stage = 'preflight'

    async def close(name, callback):
        try:
            await bounded(callback(), 1.5, stage=name + '_close', unsettled=unsettled)
            report['cleanup'].append({'resource': name, 'status': 'local_call_returned'})
            return True
        except Exception as exc:
            report['cleanup'].append({'resource': name, 'status': 'unconfirmed', 'error_type': type(exc).__name__})
            return False

    async def wifi(client, which):
        result = await prepare_network(client, sdk.diagnostics)
        report['wifi_snapshots'][which] = {k: result[k] for k in ('value', 'source', 'availability', 'reason', 'observed_at')}
        if 'cleanup' in result:
            report['wifi_snapshots'][which]['cleanup'] = result['cleanup']

    try:
        sdk = PmdDvtSDK()
        service_class = preflight()
        stage = 'paired_usb'
        client = await bounded(sdk.connect(serial=args.device_id, connection_type='USB', autopair=False, pair_timeout=0),
                               4, stage=stage, unsettled=unsettled)
        owners.append(('lockdown', client.close))
        mux = getattr(getattr(client, 'service', None), 'mux_device', None)
        if client.udid != args.device_id or client.paired is not True or getattr(mux, 'connection_type', None) != 'USB':
            raise ValueError('Trusted paired USB identity required')
        provider = client
        if args.route == 'rsd':
            stage = 'rsd_over_usb'
            if version_route(client.all_values, 'auto')['route'] != 'windows_usb_rsd_coredevice':
                raise ValueError('Reviewed RSD-over-USB route unavailable')
            owner = sdk.rsd_owner(client)
            owners.append(('rsd', owner.aclose))
            provider = await bounded(owner.aopen(), 6, stage=stage, unsettled=unsettled)
            validate_rsd(provider, args.device_id, client.all_values)
        if args.with_wifi_association:
            stage = 'wifi_before'
            await wifi(client, 'before')
        stage = 'pcapd_open'
        pcap = service_class(provider)
        report['service_name'] = pcap.service_name
        owners.append(('pcapd', pcap.close))
        await bounded(pcap.connect(), 2, stage=stage, unsettled=unsettled)
        stage = 'pcapd_read'
        await bounded(collect(pcap.service, sample), WINDOW_S + .5, stage=stage, unsettled=unsettled)
        owners.pop()
        closed = await close('pcapd', pcap.close)
        if closed and args.with_wifi_association:
            stage = 'wifi_after'
            await wifi(client, 'after')
        if closed:
            report['status'] = ('complete' if sample['end_reason'] in ('window_elapsed', 'packet_budget', 'framed_byte_budget')
                                else 'partial')
    except Exception as exc:
        report.update(error_stage=stage, error_type=type(exc).__name__)
    finally:
        for name, callback in reversed(owners):
            if not await close(name, callback):
                report['status'] = 'failed'
        report['wifi_association'] = wifi_projection(report['wifi_snapshots'])
        report['remote_capture_released'] = 'unverified'
        report['unsettled_stages'] = unsettled
    return report


def worker_command(args):
    script = str(Path(__file__).resolve())
    env = dict(os.environ)
    if os.name != 'nt':
        return [sys.executable, '-B', script, *args], env
    from perfcollectios.temperature_sidecar import _SDK_SITE_ENV, _WINDOWS_SITE_BOOTSTRAP

    env[_SDK_SITE_ENV] = os.pathsep.join(dict.fromkeys(sysconfig.get_path(k) for k in ('purelib', 'platlib')))
    env.pop('__PYVENV_LAUNCHER__', None)
    bootstrap = _WINDOWS_SITE_BOOTSTRAP + (
        'import runpy, sys\nsys.argv.pop(0)\nrunpy.run_path(sys.argv[0], run_name="__main__")\n')
    return [sys._base_executable, '-B', '-c', bootstrap, script, *args], env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--execute', action='store_true')
    mode.add_argument('--check-sdk', action='store_true', help='Verify the pinned SDK without contacting a device')
    parser.add_argument('--device-id')
    parser.add_argument('--route', choices=('usb', 'rsd'), default='usb')
    parser.add_argument('--target-pid', type=int)
    parser.add_argument('--with-wifi-association', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--_worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.check_sdk:
        service_class = preflight()
        print(json.dumps({'status': 'sdk_verified', 'device_commands': False, 'sdk_version': '11.32.0',
                          'services': [service_class.SERVICE_NAME, service_class.RSD_SERVICE_NAME]}))
        return 0
    if not args.execute:
        print(json.dumps({'status': 'describe_only', 'device_commands': False, 'format': FORMAT,
                          'window_s': WINDOW_S, 'packet_limit': MAX_PACKETS, 'framed_byte_limit': MAX_FRAMED_BYTES}))
        return 0
    if (not args.device_id or len(args.device_id) > 128 or (not args._worker and args.output is None) or
            (args.target_pid is not None and not 0 < args.target_pid < 2**31)):
        parser.error('execution requires a paired USB serial, fresh output, and valid optional PID')
    if args._worker:
        logging.disable(logging.CRITICAL)
        with contextlib.redirect_stdout(sys.stderr):
            report = asyncio.run(capture(args))
        print(json.dumps(report, allow_nan=False))
        return 0
    child_args = ['--execute', '--_worker', f'--device-id={args.device_id}', f'--route={args.route}']
    if args.target_pid is not None:
        child_args.append(f'--target-pid={args.target_pid}')
    if args.with_wifi_association:
        child_args.append('--with-wifi-association')
    cmd, env = worker_command(child_args)
    with args.output.open('x', encoding='utf-8') as out:
        try:
            proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, timeout=PARENT_TIMEOUT_S, check=True,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if len(proc.stdout) > MAX_REPORT_BYTES:
                raise ValueError('pcapd report exceeded its byte limit')
            report = json.loads(proc.stdout)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            report = {'format': FORMAT, 'status': 'failed', 'error_type': type(exc).__name__,
                      'payload_retained': False, 'remote_capture_released': 'unverified'}
        out.write(json.dumps(report, allow_nan=False) + '\n')
        out.flush()
        os.fsync(out.fileno())
    return 0 if report['status'] in ('complete', 'partial') else 1


if __name__ == '__main__':
    raise SystemExit(main())
