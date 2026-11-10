"""Read a redacted DeviceInfo snapshot or observe a target's network path over paired USB."""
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

from _dvt_device_snapshot import MAX_INTERFACES, MAX_REPLY_FIELDS, read_device_info_snapshot
from _dvt_network_path import FORMAT as NETWORK_FORMAT, MAX_CONNECTIONS, MAX_NOTIFICATIONS, WINDOW_S

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
PARENT_TIMEOUT_S = 40
WORK_TIMEOUT_S = 24
MAX_REPORT_BYTES = 32 * 1024
DEVICE_FORMAT = 'perfcollectios-dvt-device-info-snapshot-v1'


async def capture(serial, *, include_system=False, network_target=None):
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.frame_trace_source import bounded
    from perfcollectios.rsd_route import validate_rsd, version_route

    result = {'format': NETWORK_FORMAT if network_target else DEVICE_FORMAT, 'status': 'failed',
              'queries': [], 'cleanup': [], 'raw_retained': False, 'network_monitor_started': False}
    resources, unsettled = [], []
    stage = 'sdk_preflight'
    try:
        sdk = PmdDvtSDK()
        sdk.configure_capacity('minimal')
        if network_target:
            from _dvt_network_path import prepare_network_monitor, read_network_path

            stage = 'network_sdk_preflight'
            monitor_factory, date_type = prepare_network_monitor()

        async def call(coro, name, limit):
            return await bounded(sdk.budget.guard(coro), limit, stage=name, unsettled=unsettled)

        async with asyncio.timeout(WORK_TIMEOUT_S):
            stage = 'paired_usb'
            client = await call(sdk.connect(serial=serial, connection_type='USB', autopair=False, pair_timeout=0), stage, 4)
            resources.append(('lockdown', client.close))
            usb = getattr(getattr(client, 'service', None), 'mux_device', None)
            if client.udid != serial or client.paired is not True or getattr(usb, 'connection_type', None) != 'USB':
                raise ValueError('Trusted USB identity required')
            stage = 'developer_mode'
            if await call(client.get_developer_mode_status(), stage, 2) is not True:
                raise ValueError('Developer Mode must already be enabled')
            route = version_route(client.all_values, 'auto')['route']
            result['transport_route'] = route
            provider = client
            if route == 'windows_usb_rsd_coredevice':
                stage = 'rsd'
                owner = sdk.rsd_owner(client)
                resources.append(('rsd', owner.aclose))
                provider = await call(owner.aopen(), stage, 6)
                validate_rsd(provider, serial, client.all_values)
            stage = 'dvt'
            dvt = sdk.dvt(provider)
            resources.append(('dvt', dvt.close))
            await call(dvt.connect(), stage, 4)
            stage = 'device_info'
            info = sdk.device_info(dvt)
            resources.append(('device_info', info.close))
            await call(info.connect(), stage, 2)
            if network_target:
                stage = 'read_network_path'
                pid, name = network_target
                await read_network_path(info, dvt, monitor_factory, date_type, sdk.budget, call, pid, name, result)
            else:
                stage = 'read_selectors'
                await read_device_info_snapshot(info, sdk.budget.guard, include_system=include_system,
                                                queries=result['queries'])
                observed = sum(query['status'] == 'observed' for query in result['queries'])
                if observed:
                    result['status'] = 'complete' if observed == len(result['queries']) else 'partial'
    except Exception as exc:
        result.update(error_stage=stage, error_type=type(exc).__name__)
    finally:
        for name, close in reversed(resources):
            try:
                await bounded(close(), 2, stage=name + '_close', unsettled=unsettled)
                result['cleanup'].append({'resource': name, 'status': 'closed'})
            except Exception as exc:
                result['cleanup'].append({'resource': name, 'status': 'failed', 'error_type': type(exc).__name__})
                result['status'] = 'failed'
        result['unsettled_stages'] = unsettled
    return result


def worker_command(args):
    script = str(Path(__file__).resolve())
    env = dict(os.environ)
    if os.name != 'nt':
        return [sys.executable, '-B', script, *args], env
    # Reap the actual CPython process on Windows, then process the pinned
    # environment's .pth files before importing the SDK.
    from perfcollectios.temperature_sidecar import _SDK_SITE_ENV, _WINDOWS_SITE_BOOTSTRAP

    paths = tuple(dict.fromkeys(sysconfig.get_path(key) for key in ('purelib', 'platlib')))
    env[_SDK_SITE_ENV] = os.pathsep.join(paths)
    env.pop('__PYVENV_LAUNCHER__', None)
    bootstrap = _WINDOWS_SITE_BOOTSTRAP + (
        "import runpy, sys\n"
        "sys.argv.pop(0)\n"
        "sys.path.insert(0, os.path.dirname(sys.argv[0]))\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    return [sys._base_executable, '-B', '-c', bootstrap, script, *args], env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--device-id', help='Explicit paired USB serial')
    parser.add_argument('--output', type=Path, help='Fresh JSON file for the redacted snapshot')
    parser.add_argument('--include-system', action='store_true', help='Also read systemInformation once')
    parser.add_argument('--network-path-pid', type=int, help='Observe one PID for five seconds')
    parser.add_argument('--target-name', help='Exact runningProcesses name for the PID')
    parser.add_argument('--_worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    network_target = None
    if args.network_path_pid is not None or args.target_name is not None:
        if (args.network_path_pid is None or not 0 < args.network_path_pid <= 2**31 - 1 or
                not args.target_name or len(args.target_name) > 128 or args.include_system):
            parser.error('network path mode requires a valid PID and exact target name, without --include-system')
        network_target = args.network_path_pid, args.target_name
    if not args.execute:
        if network_target:
            print(json.dumps({'status': 'describe_only', 'device_commands': False, 'format': NETWORK_FORMAT,
                              'window_s': WINDOW_S, 'parent_timeout_s': PARENT_TIMEOUT_S,
                              'max_notifications': MAX_NOTIFICATIONS, 'max_connections': MAX_CONNECTIONS,
                              'max_interfaces': MAX_INTERFACES}))
            return 0
        queries = ['networkInformation', 'hardwareInformation']
        if args.include_system:
            queries.append('systemInformation')
        print(json.dumps({'status': 'describe_only', 'device_commands': False, 'queries': queries,
                          'query_timeout_s': 3, 'parent_timeout_s': PARENT_TIMEOUT_S,
                          'max_reply_fields': MAX_REPLY_FIELDS, 'max_interfaces': MAX_INTERFACES}))
        return 0
    if not args.device_id or len(args.device_id) > 128 or (not args._worker and args.output is None):
        parser.error('execution requires an explicit paired USB serial and a fresh --output file')
    if args._worker:
        logging.disable(logging.CRITICAL)
        with contextlib.redirect_stdout(sys.stderr):
            result = asyncio.run(capture(args.device_id, include_system=args.include_system, network_target=network_target))
        data = json.dumps(result, allow_nan=False)
        if len(data.encode('utf-8')) > MAX_REPORT_BYTES:
            raise ValueError('DeviceInfo snapshot exceeds its byte budget')
        print(data)
        return 0
    child_args = ['--execute', '--_worker', '--device-id', args.device_id]
    report_format = DEVICE_FORMAT
    if args.include_system:
        child_args.append('--include-system')
    if network_target:
        report_format = NETWORK_FORMAT
        child_args.extend([f'--network-path-pid={args.network_path_pid}', f'--target-name={args.target_name}'])
    cmd, env = worker_command(child_args)
    with args.output.open('x', encoding='utf-8') as out:
        try:
            child = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=PARENT_TIMEOUT_S, check=True,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if len(child.stdout) > MAX_REPORT_BYTES:
                raise ValueError('DeviceInfo snapshot exceeds its byte budget')
            report = json.loads(child.stdout)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            report = {'format': report_format, 'status': 'failed',
                      'error_type': type(exc).__name__, 'raw_retained': False}
        data = json.dumps(report, ensure_ascii=True, allow_nan=False) + '\n'
        if len(data.encode('utf-8')) > MAX_REPORT_BYTES:
            report = {'format': report_format, 'status': 'failed',
                      'error_type': 'ReportByteBudget', 'raw_retained': False}
            data = json.dumps(report) + '\n'
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    return 0 if report['status'] in ('complete', 'partial') else 1


if __name__ == '__main__':
    raise SystemExit(main())
